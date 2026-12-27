"""Before an install starts: what is on the server, and what will be done.

Reported: nothing checked whether netgen was on the server already, whether
an upgrade would do, or what was missing (DPDK, Ollama, ...).

The check is one sh script. Here it runs for real, against pretend servers:
a directory each, holding only the files and programs the test puts there.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

from utils import server_probe as sp

TOOLS = ["cat", "sed", "tr", "head", "tail", "grep", "awk", "id", "true"]


class Host:
    """A server: ``root`` is its file system."""

    def __init__(self, root: Path):
        self.root, self.bin = root, root / "bin"
        for d in ("bin", "opt", "tmp", "etc/systemd/system", "run/systemd/system", "sys", "proc"):
            (root / d).mkdir(parents=True)
        for t in TOOLS:
            (self.bin / t).symlink_to(shutil.which(t))
        self.shell = "/bin/dash" if os.path.exists("/bin/dash") else "/bin/sh"
        (self.bin / "sh").symlink_to(self.shell)
        self.tool("uname", '[ "$1" = -r ] && echo 6.8.0-155-generic || echo x86_64')
        self.tool("df", 'echo head; echo "/dev/sda1 90000000 1 62914560 1% /"')
        self.tool("id", "echo 0")
        self.tool("python3", "echo Python 3.12.3")
        self.tool("systemctl", "echo inactive; exit 3")
        self.tool("curl", "exit 0")
        self.file("etc/os-release", 'NAME=x\nPRETTY_NAME="Ubuntu 24.04.1 LTS"\n'
                  'ID=ubuntu\nVERSION_ID="24.04"\n')

    def tool(self, name, script):
        (self.bin / name).unlink(missing_ok=True)
        self.file(f"bin/{name}", f"#!{self.shell}\n{script}\n", 0o755)

    def file(self, path, text="", mode=0o644):
        p = self.root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        p.chmod(mode)

    def api(self, **answers):
        """The netgen server's answers on its port."""
        self.port = answers.pop("port", 5050)
        cases = ""
        for path, value in answers.items():
            url = {"health": "/api/health", "devices": "/api/device/database/devices",
                   "streams": "/api/streams/stats?status=Running"}[path]
            self.file(f"api/{path}", json.dumps(value, indent=1))
            cases += f"*'127.0.0.1:{self.port}{url}') cat {self.root}/api/{path}; exit 0;;\n"
        self.tool("curl", f'case "$*" in\n{cases}*127.0.0.1*) exit 7;; esac\nexit 0')

    def ask(self, user="root") -> sp.ServerState:
        cmd = sp.probe_command()
        for place in ("/etc/", "/opt/", "/var/run/", "/usr/", "/lib/systemd", "/sys/", "/proc/", "/run/systemd"):
            cmd = re.sub(rf"(?<![\w*]){re.escape(place)}",
                         f"{self.root}/{place.strip('/').replace('var/run', 'run')}"
                         + ("/" if place.endswith("/") else ""), cmd)
        before = self.files()
        out = subprocess.run([self.shell, "-c", cmd], capture_output=True, text=True, timeout=30,
                             cwd=self.root, env={"PATH": str(self.bin)})
        assert out.stderr == "" and out.returncode == 0, out.stderr
        assert self.files() == before, "the check changed something"
        return sp.parse_probe("Welcome!\n" + out.stdout, "lab-1", user)

    def files(self):
        return sorted((str(p), p.lstat().st_mtime_ns) for p in self.root.rglob("*"))


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path / "srv")


def _list(state):
    return {c.name: (c.mark, c.text) for c in sp.checks(state)}


RELEASE = sp.Source("release", "0.5.428", "v0.5.428, 196 MB", automatic=True)
COPY = sp.Source("release", "0.5.428", "v0.5.428, 196 MB")
WHEEL = sp.Source("wheel", "0.5.428", "a.whl")
PACKAGE = sp.Source("package", "0.5.428", "a.tar.gz")


# ─────────────────────────────────────────────── the script, for real


def test_a_fresh_server(host):
    s = host.ask()
    assert s.complete and not s.installed and s.sudo and s.arch == "x86_64"
    assert s.os_name == "Ubuntu 24.04.1 LTS" and s.python == "3.12.3"
    assert _list(s) == {
        "netgen server": (sp.NONE, "not installed"),
        "Docker": (sp.WARN, "not installed. BGP, OSPF, IS-IS and DHCP need it. "
                            "Install it in the admin console, under Basic tools. Or on "
                            "the server: sudo apt update && sudo apt install docker.io"),
        "VRF kernel module": (sp.UNKNOWN, "could not be checked"),
        "DPDK": (sp.NONE, "not installed"),
        "Ollama (AI assistant)": (sp.NONE, "not installed (optional)"),
        "Internet": (sp.OK, "the server can reach GitHub"),
        "Free space": (sp.OK, "60 GB in /opt, 60 GB in /tmp"),
    }
    plan = sp.make_plan(s, RELEASE, dpdk=True)
    assert (plan.kind, plan.title, plan.action) == (
        sp.FRESH, "Install netgen v0.5.428 on lab-1", "Install")
    assert plan.steps == [
        "The server downloads the full package (v0.5.428, 196 MB) from GitHub.",
        "Install DPDK: 10 to 30 minutes, reserves memory (hugepages)."]
    assert plan.server_downloads and plan.dpdk and not plan.default_cancel
    assert not plan.warnings and not plan.blockers and not plan.offer_dpdk_only


def _package_install(host, version="0.5.427", dpdk_only=True):
    host.file("etc/systemd/system/netgen-server.service",
              "[Service]\nExecStart=/opt/netgen-server/netgen-venv/bin/ostg-server --port 5050\n")
    host.file("opt/netgen-server/bin/netgen-install",
              "#!/bin/sh\n" + ("# --dpdk-only\n" if dpdk_only else ""), 0o755)
    (host.root / "opt/netgen-server/netgen-venv/lib/python3.10/site-packages"
     / f"ostg_trafficgen-{version}.dist-info").mkdir(parents=True)
    host.tool("systemctl", 'case "$*" in "is-active netgen-server"|"is-active docker") '
                           "echo active;; *) echo inactive; exit 3;; esac")
    host.tool("docker", "echo 29.6.1")


def _dpdk(host):
    host.tool("pkg-config", "echo 24.11.1")
    host.file("usr/local/bin/tx_worker", "#!/bin/sh\n", 0o755)
    host.file("sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages", "4096\n")


def test_a_running_server_with_devices_and_streams(host):
    _package_install(host)
    host.api(health={"status": "ok", "netgen_version": "0.5.427", "running_version": "0.5.427"},
             devices={"count": 12, "devices": [
                 {"device_id": "d%d" % i, "note": '"count": 99'} for i in range(12)]},
             streams={"active_streams": [
                 {"name": "a", "status": "Running"}, {"name": "b", "status": "Running"},
                 {"name": "c", "status": "Stopped"}, {"name": "d", "status": "Running"}]})
    host.tool("modprobe", '[ "$1" = -n ] || exit 9')
    host.tool("ollama", "exit 9")
    s = host.ask()
    assert (s.version, s.running, s.devices, s.streams) == ("0.5.427", True, 12, 3)
    found = _list(s)
    assert found["netgen server"] == (sp.OK, "v0.5.427, running, 12 devices, 3 running streams")
    assert found["Docker"] == (sp.OK, "running (29.6.1)")
    assert found["VRF kernel module"][0] == sp.OK
    assert found["Ollama (AI assistant)"] == (sp.OK, "installed, not running")
    plan = sp.make_plan(s, RELEASE, dpdk=True)
    assert plan.kind == sp.UPGRADE and plan.action == "Upgrade"
    assert plan.title == "Upgrade netgen on lab-1 from v0.5.427 to v0.5.428"
    assert "12 devices and 3 running streams will be interrupted." in plan.warnings
    assert "Restart the netgen server." in plan.steps and not plan.default_cancel


def test_the_count_of_devices_in_either_order(host):
    _package_install(host)
    host.api(health={"status": "ok", "netgen_version": "0.5.427"},
             devices={"devices": [{"name": "x"}], "count": 1},
             streams={"active_streams": []})
    s = host.ask()
    assert (s.devices, s.streams) == (1, 0)
    assert sp.make_plan(s, RELEASE, False).warnings == ["1 device will be interrupted."]


def test_an_old_install_on_another_port(host):
    """The first servers: /opt/OSTG, unit ostg-server, system Python."""
    (host.root / "opt/OSTG").mkdir()
    host.file("etc/systemd/system/ostg-server.service",
              "[Service]\nExecStart=/usr/local/bin/ostg-server --port 6060\n")
    (host.root / "usr/local/lib/python3.12/dist-packages/ostg_trafficgen-0.4.9.dist-info"
     ).mkdir(parents=True)
    host.tool("systemctl", '[ "$2" = ostg-server ] && echo active || exit 3')
    host.api(port=6060, health={"status": "ok"}, devices={"count": 0, "devices": []})
    s = host.ask()
    assert s.installed and s.running and s.api and s.version == "0.4.9"
    assert s.files == "old" and not s.dpdk_only
    assert sp.make_plan(s, RELEASE, True).title == (
        "Upgrade netgen on lab-1 from v0.4.9 to v0.5.428")


def test_the_version_the_service_uses_counts(host):
    """After the move to the package the old wheel is still there."""
    _package_install(host, "0.5.427")
    (host.root / "usr/local/lib/python3.12/dist-packages/ostg_trafficgen-0.5.300.dist-info"
     ).mkdir(parents=True)
    assert host.ask().version == "0.5.427"


def test_only_a_unit_is_left(host):
    host.file("etc/systemd/system/netgen-server.service", "[Service]\nExecStart=/gone\n")
    s = host.ask()
    assert s.installed and not s.running and s.version == ""
    assert _list(s)["netgen server"] == (sp.WARN, "installed, version unknown, not running")
    plan = sp.make_plan(s, RELEASE, True)
    assert plan.kind == sp.REPLACE and "version is unknown" in plan.warnings[0]


def test_dpdk_parts(host):
    _dpdk(host)
    s = host.ask()
    assert s.dpdk_ready and _list(s)["DPDK"] == (sp.OK, "installed (24.11.1)")
    host.tool("ldd", "echo '  librte_eal.so.25 => not found'")
    assert _list(host.ask())["DPDK"][1] == (
        "incomplete, missing: traffic program that fits the libraries")
    host.tool("ldd", "echo '  libc.so.6 => /lib/libc.so.6'")
    host.file("sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages", "0\n")
    assert _list(host.ask())["DPDK"][1] == "incomplete, missing: reserved memory (hugepages)"
    # Without pkg-config the loader's list says it.
    host.tool("pkg-config", "exit 1")
    host.tool("ldconfig", "echo 'librte_eal.so.25 (libc6,x86-64) => /usr/local/lib/x'")
    host.file("sys/kernel/mm/hugepages/hugepages-1048576kB/nr_hugepages", "16\n")
    s = host.ask()
    assert s.dpdk_ready and s.hugepages == 16 and _list(s)["DPDK"] == (sp.OK, "installed")


PACKAGED = "opt/netgen-server/share/netgen/resources/dpdk/tx_worker/build/tx_worker"
VENV = "opt/netgen-server/netgen-venv/lib/python3.10/site-packages/resources/dpdk/tx_worker/build/tx_worker"


def test_the_program_from_the_package_is_no_dpdk(host):
    """Seen on two servers that never had DPDK: "incomplete, missing:
    libraries, traffic program that fits the libraries, ...". Every netgen
    package brings a program that needs the libraries of DPDK."""
    from utils import install_log as il
    _package_install(host)
    host.file(PACKAGED, "#!/bin/sh\n", 0o755)
    host.file(VENV, "#!/bin/sh\n", 0o755)
    (host.root / "opt/OSTG").symlink_to(host.root / "opt/netgen-server/share/netgen")
    host.tool("ldd", "echo '  librte_eal.so.25 => not found'")
    host.tool("pkg-config", "exit 1")
    for pages in ("0", "512"):  # hugepages may be there for other software
        host.file("sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages", pages + "\n")
        s = host.ask()
        assert s.worker == "broken" and _list(s)["DPDK"] == (sp.NONE, "not installed")
        assert not s.dpdk_partly
        # The box at the end, and the plan.
        assert il.dpdk_sentence(None, False, partly=s.dpdk_partly)[0] == (
            "DPDK: not installed, as chosen.")
        assert sp.make_plan(s, RELEASE, dpdk=True).dpdk
    # With the libraries of somebody else there is a part of it.
    host.tool("pkg-config", "echo 21.11.1")
    s = host.ask()
    assert s.dpdk_partly and "that fits the libraries" in _list(s)["DPDK"][1]


# pkg-config, as far as the check needs it: it looks into the folders of
# PKG_CONFIG_PATH in that order, then into its own ones.
PKG_CONFIG = r"""
IFS=:
for d in $PKG_CONFIG_PATH {root}/usr/lib/x86_64-linux-gnu/pkgconfig; do
  [ -f "$d/libdpdk.pc" ] || continue
  case "$1" in
    --modversion) sed -n 's/^Version: *//p' "$d/libdpdk.pc" ;;
    --variable=libdir) sed -n 's/^libdir=//p' "$d/libdpdk.pc" ;;
  esac
  exit 0
done
exit 1"""
# ldd: the program needs librte_eal.so.25. "rpath" in it: the folder that the
# installer wrote into it.
LDD = r"""
IFS=:
for d in $(sed -n 's/^rpath=//p' "$1") $LD_LIBRARY_PATH; do
  if [ -e "$d/librte_eal.so.25" ]; then echo "  librte_eal.so.25 => $d/librte_eal.so.25"; exit 0; fi
done
echo '  librte_eal.so.25 => not found'"""


def _dpdk_in(host, prefix, version, lib="librte_eal.so.25"):
    libdir = f"{prefix}/lib/x86_64-linux-gnu"
    host.file(f"{libdir}/pkgconfig/libdpdk.pc",
              f"libdir={host.root}/{libdir}\nVersion: {version}\n")
    host.file(f"{libdir}/{lib}")
    host.tool("pkg-config", PKG_CONFIG.replace("{root}", str(host.root)))
    host.tool("ldd", LDD)
    host.file("sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages", "1024\n")
    return f"{host.root}/{libdir}"


@pytest.mark.parametrize("rpath", [True, False])
@pytest.mark.parametrize("other", ["", "usr/local", "usr"])
def test_netgens_own_dpdk(host, other, rpath):
    """install_dpdk.sh puts it into /opt/netgen-dpdk when the usual place has
    one of somebody else. The check said that DPDK was missing."""
    libdir = _dpdk_in(host, "opt/netgen-dpdk", "24.11.1")
    if other:
        _dpdk_in(host, other, "21.11.4", "librte_eal.so.22")
    host.file("usr/local/bin/tx_worker", f"rpath={libdir}\n" if rpath else "", 0o755)
    s = host.ask()
    assert _list(s)["DPDK"] == (sp.OK, "installed (24.11.1)") and s.dpdk_ready


def test_the_dpdk_of_nvidia_doca(host):
    """The installer uses it where it is and leaves a link for the server."""
    libdir = _dpdk_in(host, "opt/mellanox/dpdk", "22.11.0")
    host.file("usr/local/bin/tx_worker", "", 0o755)
    assert host.ask().dpdk_libs == "no"  # not used by netgen: the server finds none
    link = host.root / "usr/local/lib/x86_64-linux-gnu/pkgconfig/libdpdk.pc"
    link.parent.mkdir(parents=True)
    link.symlink_to(f"{libdir}/pkgconfig/libdpdk.pc")
    assert _list(host.ask())["DPDK"] == (sp.OK, "installed (22.11.0)")


@pytest.mark.parametrize("wheel", [False, True])
def test_the_program_that_the_server_would_start(host, wheel, monkeypatch):
    """In the order of _resolve_tx_worker_bin() in utils/dpdk_tx_worker.py."""
    from utils import dpdk_tx_worker
    packaged = VENV
    if wheel:
        host.file("etc/systemd/system/netgen-server.service",
                  "[Service]\nExecStart=/usr/local/bin/ostg-server --port 5050\n")
        packaged = "usr/local/lib/python3.12/dist-packages/resources/dpdk/tx_worker/build/tx_worker"
    else:
        _package_install(host)
    real = os.path.exists

    def server():
        """What the server finds. (Its own package is not on this pretend
        server; that place is the last one here.)"""
        def exists(path):
            path = str(path)
            return real(path) if path.startswith(str(host.root)) else real(f"{host.root}{path}")
        monkeypatch.setattr(dpdk_tx_worker.os.path, "exists", exists)
        try:
            found = dpdk_tx_worker._resolve_tx_worker_bin()
        finally:
            monkeypatch.setattr(dpdk_tx_worker.os.path, "exists", real)
        found = found.replace(str(host.root), "")
        return found if real(f"{host.root}{found}") else "/" + packaged

    host.tool("ldd", "echo")
    places = [packaged, "opt/OSTG/resources/dpdk/tx_worker/build/tx_worker",
              "opt/netgen/resources/dpdk/tx_worker/build/tx_worker", "usr/local/bin/tx_worker"]
    assert host.ask().worker == "no"
    for place in places:
        host.file(place, "", 0o644)  # the server makes it executable itself
        s = host.ask()
        # The answer is cut at 80 letters, and the test's folder is long.
        assert s.worker == "ok" and f"{host.root}/{place}".startswith(s.worker_path), s
        assert _raw_worker(host) == f"/{place}" == server()
    host.file("srv/mine", "")
    host.tool("systemctl", 'case "$*" in *Environment*) echo "Environment=A=1 '
                           f'TX_WORKER_BIN={host.root}/srv/mine B=2";; *) echo active;; esac')
    monkeypatch.setenv("TX_WORKER_BIN", f"{host.root}/srv/mine")
    assert _raw_worker(host) == "/srv/mine" == server()


def _raw_worker(host):
    """The program that the check looked at."""
    seen = []
    real = sp.parse_probe
    try:
        sp.parse_probe = lambda text, *a: seen.append(text) or real(text, *a)
        host.ask()
    finally:
        sp.parse_probe = real
    line, = [x for x in seen[0].splitlines() if x.startswith("ng-worker ")]
    return line.split(" ", 2)[2].replace(str(host.root), "")


def test_docker_and_vrf(host):
    host.tool("docker", "exit 1")
    host.tool("modprobe", "exit 1")
    s = host.ask()
    assert s.docker == "stopped" and s.vrf is False
    assert "sudo apt install linux-modules-extra-6.8.0-155-generic" in _list(s)["VRF kernel module"][1]
    (host.root / "sys/module/vrf").mkdir(parents=True)
    assert host.ask().vrf is True


@pytest.mark.parametrize("tools,internet,can_download", [
    (dict(curl="exit 0"), True, True),
    (dict(curl="exit 28"), False, False),
    # github.com answers, the host with the files does not.
    (dict(curl='case "$*" in *release-assets*) exit 7;; esac'), False, False),
    (dict(wget="exit 8"), True, True),      # any answer will do
    (dict(wget="exit 4"), False, False),
    (dict(), None, False),
])
def test_internet(host, tools, internet, can_download):
    (host.bin / "curl").unlink()
    for name, script in tools.items():
        host.tool(name, script)
    s = host.ask()
    assert (s.internet, s.can_download) == (internet, can_download)
    plan = sp.make_plan(s, RELEASE, dpdk=True)
    assert plan.server_downloads == bool(can_download)
    if can_download:
        assert plan.steps[0].startswith("The server downloads")
    else:
        assert plan.steps[0].startswith("This computer downloads the full package")
    # Asked to copy: the server does not download, whatever it could.
    assert not sp.make_plan(s, COPY, True).server_downloads


# What the installer in the package refuses is found out here: before 230 MB
# are copied, and before the server that is there is moved away.


def _blockers(state, source=None):
    return sp.make_plan(state, source or RELEASE, False).blockers


@pytest.mark.parametrize("release,ok", [
    ('PRETTY_NAME="Ubuntu 22.04.5 LTS"\nID=ubuntu\nVERSION_ID="22.04"\n', True),
    ('PRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\nID=debian\nVERSION_ID="12"\n', False),
    ('PRETTY_NAME="Ubuntu 25.10"\nID=ubuntu\nVERSION_ID="25.10"\n', False),
    ("", True),         # not known: the installer looks again
])
def test_a_system_that_netgen_does_not_run_on(host, release, ok):
    host.file("etc/os-release", release)
    found = _blockers(host.ask())
    if ok:
        assert found == []
    else:
        name = re.search('PRETTY_NAME="(.*)"', release).group(1)
        assert found == [f"lab-1 runs {name}. netgen needs Ubuntu 22.04, 24.04 or 26.04."]
    assert _blockers(host.ask(), WHEEL) == []


def test_ubuntu_26_needs_a_package_that_knows_it(host):
    """The installer in release 0.5.429 refuses it, after 230 MB were copied."""
    host.file("etc/os-release", 'PRETTY_NAME="Ubuntu 26.04.1 LTS"\nID=ubuntu\nVERSION_ID="26.04"\n')
    s = host.ask()
    for kind in (True, False):
        (reason,) = _blockers(s, sp.Source("release", "0.5.429", "v0.5.429, 230 MB", kind))
        assert reason.startswith("lab-1 runs Ubuntu 26.04.1 LTS. ")
        assert "v0.5.429" in reason and '"File on this computer"' in reason
    assert _blockers(s, sp.Source("release", "0.5.430", "v0.5.430, 230 MB", True)) == []
    # A file can be newer than its version says: its own installer decides.
    assert _blockers(s, sp.Source("package", "0.5.429", "netgen-server-0.5.429-linux-x86_64.tar.gz")) == []


def test_the_systems_are_those_of_the_installer():
    from tests.test_netgen_install_dpdk_option import load
    assert {" ".join(s) for s in load("nic").SUPPORTED_DISTROS} == set(sp.SUPPORTED_SYSTEMS)


def test_a_container_without_systemd(host):
    (host.root / "run/systemd/system").rmdir()
    (reason,) = _blockers(host.ask())
    assert "does not run systemd" in reason and "container" in reason


@pytest.mark.parametrize("name,group,cmdline,words", [
    ("nginx", "0::/system.slice/nginx.service", "nginx",
     "Port 5050 on lab-1 is used by another program (nginx, process 77), and netgen needs it."),
    ("ostg-server", "0::/system.slice/ostg-server.service", "ostg-server",
     "sudo systemctl disable --now ostg-server"),
    ("python3", "0::/user.slice/session-1.scope", "python3\0/root/run_tgen_server.py\0",
     "sudo kill 77"),
    ("ostg-server", "0::/system.slice/netgen-server.service", "ostg-server", ""),
])
def test_another_program_has_the_port(host, name, group, cmdline, words):
    # A helper of the same service can be listed first.
    host.tool("ss", f"""printf '%s\\n' 'LISTEN 0 9 *:5050 *:* users:(("{name}",pid=77,fd=5),("sh",pid=78,fd=5))'""")
    host.file("proc/77/cgroup", group + "\n")
    host.file("proc/77/cmdline", cmdline)
    host.file("proc/78/cgroup", "0::/x\n")
    found = _blockers(host.ask())
    if words:
        assert len(found) == 1 and words in found[0]
    else:
        assert found == [] and host.ask().port == "netgen"
    host.tool("ss", "exit 0")
    assert host.ask().port == "free" and _blockers(host.ask()) == []


def test_too_little_space(host):
    def df(opt, tmp):
        host.tool("df", f"""case $2 in */opt) n={opt} ;; *) n={tmp} ;; esac
echo head; echo "/dev/sda1 90000000 1 $n 1% /\"""")
    df(1_000_000, 90_000_000)
    (reason,) = _blockers(host.ask())
    assert reason == ("Not enough disk space in /opt on lab-1: netgen needs 1.7 GB, "
                      "976 MB is free.")
    df(90_000_000, 102_400)
    (reason,) = _blockers(host.ask())
    assert "in /tmp" in reason and "netgen needs 260 MB, 100 MB is free" in reason
    # A failed try leaves 700 MB. The next one removes them first.
    host.tool("du", """case "$*" in *netgen-server.failed*) echo "900000 x"; echo "1 y" ;;
*/tmp/netgen-install.*) echo "250000 x" ;; esac""")
    df(1_000_000, 102_400)
    s = host.ask()
    assert s.space == {"/opt": 1_900_001, "/tmp": 352_400} and _blockers(s) == []


def test_the_folder_in_tmp_is_the_one_that_the_install_makes():
    from utils import server_release as sr
    assert sr.REMOTE_DIR_TEMPLATE.rstrip("X") + "*" in sp.probe_command()


def test_dpdk_needs_space_too():
    warned = [w for w in sp.make_plan(_state(
        space={"/opt": 3 << 20}, dpdk_libs="no", worker="no", hugepages=0), RELEASE, True).warnings
        if "DPDK needs 2.0 GB more in /opt" in w]
    assert len(warned) == 1
    assert not any("more in /opt" in w for w in sp.make_plan(
        _state(space={"/opt": 3 << 20}), RELEASE, True).warnings), "it is there already"


def test_what_the_protocols_still_need():
    assert sp.missing_for_protocols(_state()) == [] == sp.missing_for_protocols(None)
    assert sp.missing_for_protocols(_state(docker="unknown", vrf=None)) == []
    (one,) = sp.missing_for_protocols(_state(docker="missing"))
    assert "Docker is not installed" in one and "sudo apt install docker.io" in one
    assert "admin console, under Basic tools" in one
    one, two = sp.missing_for_protocols(_state(docker="stopped", vrf=False, kernel="6.8.0-1-x"))
    assert "sudo systemctl enable --now docker" in one
    assert "sudo apt install linux-modules-extra-6.8.0-1-x" in two


def test_a_user_without_sudo(host):
    host.tool("id", "echo 1000")
    s = host.ask("lab")
    assert s.sudo is False and s.complete
    assert "needs sudo without a password" in sp.make_plan(s, RELEASE, True).blockers[0]
    host.tool("sudo", '[ "$1" = -n ] && shift && exec "$@"')
    s = host.ask("lab")
    assert s.sudo and not sp.make_plan(s, RELEASE, True).blockers


def test_a_running_install(host):
    host.file("run/netgen-install.pid", f"{os.getpid()}\n")
    assert host.ask().install_pid == str(os.getpid())
    host.file("run/netgen-install.pid", "999999\n")
    assert host.ask().install_pid == ""


def test_a_server_where_things_hang(host):
    """Every step that could hang is limited; those that can't be asked
    are reported as unknown."""
    if not (shutil.which("timeout") or shutil.which("gtimeout")):
        host.tool("timeout", 'n=$1; shift; "$@" & p=$!; (sleep 0.2; kill $p) >/dev/null 2>&1 &\nwait $p')
        (host.bin / "sleep").symlink_to(shutil.which("sleep"))
    else:
        (host.bin / "timeout").symlink_to(shutil.which("timeout") or shutil.which("gtimeout"))
        (host.bin / "sleep").symlink_to(shutil.which("sleep"))
    host.tool("docker", "exec sleep 60")
    host.tool("systemctl", "exec sleep 60")
    start = time.monotonic()
    s = host.ask()
    assert s.complete and s.docker == "stopped"
    assert time.monotonic() - start < 25


# ───────────────────────────────────────────── answers that make no sense


def test_answers_that_make_no_sense():
    s = sp.parse_probe("\n".join((
        "ng-", "ng-version $(rm -rf /)", "ng-devices many", "ng-streams -1",
        "ng-running 12 34", "ng-space /opt", "ng-space /tmp lots", "ng-hugepages",
        "ng-os <b>x</b>" + "y" * 500, "ng-internet maybe", "something else")))
    assert not s.complete and s.version == "" and not s.installed
    assert (s.devices, s.streams, s.install_pid, s.hugepages, s.internet) == (
        None, None, "", None, None)
    assert s.space == {} and "<" not in s.os_name and len(s.os_name) <= 80
    assert _list(s)["netgen server"] == (sp.UNKNOWN, "could not be checked")
    plan = sp.make_plan(s, RELEASE, True)
    assert plan.kind == sp.UNSURE and "could not be checked completely" in plan.warnings[0]
    assert plan.server_downloads, "not known: let it try, this computer helps out"


# ───────────────────────────────────────────────────── what will be done


def _state(**kw):
    base = dict(host="lab-1", complete=True, sudo=True, arch="x86_64", python="3.12.3",
                docker="running", vrf=True, dpdk_libs="24.11", worker="ok", hugepages=4096,
                ollama="missing", internet=True, can_download=True,
                space={"/opt": 60 << 20}, unit="netgen-server", service="active",
                files="package", version="0.5.428", dpdk_only=True, api=True,
                devices=0, streams=0)
    base.update(kw)
    return sp.ServerState(**base)


def test_the_same_version_is_there():
    plan = sp.make_plan(_state(), RELEASE, True)
    assert plan.kind == sp.REINSTALL and plan.action == "Reinstall"
    assert plan.title == "netgen v0.5.428 is already on lab-1"
    assert plan.default_cancel and not plan.offer_dpdk_only


def test_only_dpdk_is_missing():
    no_dpdk = dict(dpdk_libs="no", worker="no", hugepages=0)
    plan = sp.make_plan(_state(**no_dpdk), RELEASE, True)
    assert plan.offer_dpdk_only and not plan.default_cancel
    # DPDK is not wanted, or can't be had.
    assert not sp.make_plan(_state(**no_dpdk), RELEASE, False).offer_dpdk_only
    assert not sp.make_plan(_state(internet=False, **no_dpdk), RELEASE, True).offer_dpdk_only
    # An upgrade brings DPDK along: one button is enough.
    assert not sp.make_plan(_state(version="0.5.427", **no_dpdk), RELEASE, True).offer_dpdk_only


def test_a_version_that_cannot_install_dpdk_promises_nothing():
    """The newest release is there and has no option for DPDK. The box listed
    "Install DPDK" and offered the reinstall as the default: it restarts the
    server for nothing."""
    missing = dict(dpdk_only=False, dpdk_libs="no", worker="no", hugepages=0)
    for version in ("0.5.428", "0.5.500"):
        plan = sp.make_plan(_state(version=version, devices=12, **missing), RELEASE, True)
        assert not plan.dpdk and not plan.offer_dpdk_only and plan.default_cancel
        assert not any("DPDK" in step for step in plan.steps), plan.steps
        assert plan.warnings[-1] == (
            "DPDK will not be installed: netgen v0.5.428 can't do that. "
            "To get DPDK, use Tools > DPDK > Setup DPDK.")
        assert "upgrade the server first" not in " ".join(plan.warnings)
        assert plan.dpdk_not_asked == "this server package can't install DPDK"
    # DPDK is there: nothing to say, it stays.
    plan = sp.make_plan(_state(dpdk_only=False), RELEASE, True)
    assert not plan.dpdk and "Leave DPDK as it is." in plan.steps and plan.warnings == []
    # A newer version, a picked file (it may be a newer build of the same
    # version), or an old kind of install: not known, so it is tried.
    for state, source in ((_state(version="0.5.427", **missing), RELEASE),
                          (_state(**missing), PACKAGE), (_state(**missing), WHEEL),
                          (_state(**{**missing, "files": "old"}), RELEASE)):
        plan = sp.make_plan(state, source, True)
        assert plan.dpdk and not plan.default_cancel and plan.warnings == []
        assert any(step.startswith("Install DPDK") for step in plan.steps)


def test_the_server_is_newer():
    plan = sp.make_plan(_state(version="0.5.1000"), RELEASE, True)
    assert plan.kind == sp.OLDER and plan.default_cancel
    assert "has a newer netgen (v0.5.1000) than this package (v0.5.428)" in plan.title


def test_dpdk_without_internet_is_said_before_the_start():
    plan = sp.make_plan(_state(version="", unit="", files="", api=False, service="",
                               dpdk_libs="no", worker="no", hugepages=0,
                               internet=False, can_download=False), RELEASE, True)
    assert not plan.dpdk and plan.dpdk_not_asked == "the server has no internet connection"
    assert "DPDK will not be installed: it needs internet on the server." in plan.warnings
    # There already: left alone, nothing to warn about.
    plan = sp.make_plan(_state(version="0.5.427", internet=False), RELEASE, True)
    assert not plan.dpdk and plan.dpdk_not_asked == "" and plan.warnings == []
    assert "Leave DPDK as it is." in plan.steps


def test_other_things_in_the_way():
    assert "aarch64 processor" in sp.make_plan(_state(arch="aarch64"), RELEASE, True).blockers[0]
    assert sp.make_plan(_state(arch="aarch64"), WHEEL, True).blockers == []
    offline = sp.make_plan(_state(internet=False), WHEEL, False)
    assert any("needs internet on the server" in w for w in offline.warnings)
    old_python = sp.make_plan(_state(python="3.8.10"), WHEEL, False)
    assert any("Python 3.9" in w for w in old_python.warnings)


def test_versions():
    key = sp.version_key
    assert key("0.5.99") < key("0.5.428") < key("0.6.0") and key("") == key("latest") == ()
    assert sp.version_in_name("/x/netgen-server-0.5.428-linux-x86_64 (1).tar.gz") == "0.5.428"
    assert sp.version_in_name("/x/ostg_trafficgen-0.5.427-py3-none-any.whl") == "0.5.427"
    assert sp.version_in_name("/x/whatever.whl") == "" == sp.version_in_name("")
    older = sp.is_older
    assert older("0.5.99", "0.5.428") and older("0.5.428rc1", "0.5.428") and older("0.5.427", "0.5.428rc1")
    assert not any((older("0.5.428", "0.5.428rc1"), older("0.5.428", "0.5.428"), older("", "0.5.428"),
                    older("0.5.428", "unknown"), older("0.6", "0.6.0")))
    trial = _state(version="0.5.428rc1")
    assert sp.make_plan(trial, RELEASE, False).kind == sp.UPGRADE


# ─────────────────────────────────────────────────────── logging in


class _Ssh:
    """Just enough of paramiko.SSHClient."""
    closed = 0

    def __init__(self, output=(), refuse=None):
        self.output, self.refuse = list(output), refuse
        self.channel = self

    def set_missing_host_key_policy(self, _p):
        pass

    def connect(self, **kw):
        self.login = kw
        if self.refuse:
            raise self.refuse

    def exec_command(self, cmd, timeout=None):
        self.cmd = cmd
        return None, self, None

    def settimeout(self, _t):
        pass

    def recv(self, _n):
        if not self.output:
            import socket
            time.sleep(0.01)
            raise socket.timeout()
        return self.output.pop(0)

    def close(self):
        self.closed += 1


@pytest.mark.parametrize("behaviour, words", [
    ("closed", "Connection refused. No SSH server answers on this port."),
    ("hangs up", "The port is open, but no SSH server answers yet. If the "
                 "server was just started, try again in a minute."),
])
def test_a_login_that_fails_says_why(behaviour, words):
    """The real paramiko and a real port. A server that was still starting
    gave "No existing session"."""
    pytest.importorskip("paramiko")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        if behaviour == "hangs up":
            s.listen(5)

            def hang_up():
                try:
                    while True:
                        s.accept()[0].close()
                except OSError:
                    pass
            threading.Thread(target=hang_up, daemon=True).start()
        else:
            s.close()
        with pytest.raises(sp.ProbeError) as e:
            sp.check("127.0.0.1", "lab", port, password="x")
        assert str(e.value) == f"Can't log in to lab@127.0.0.1:{port}: {words}"


def test_the_usual_login_problems_have_their_own_words():
    paramiko = pytest.importorskip("paramiko")
    for error, word in [
            (paramiko.AuthenticationException("Authentication failed."), "refused the user"),
            (paramiko.PasswordRequiredException("Private key file is encrypted"), "passphrase"),
            (socket.gaierror(8, "nodename nor servname provided"), "that name"),
            (TimeoutError("timed out"), "in time"),
            (paramiko.SSHException("No existing session"), "just started"),
            (paramiko.SSHException("Incompatible ssh peer"), "Incompatible ssh peer")]:
        assert word in sp.login_problem(error), error


def test_check_logs_in_once_and_out_again(monkeypatch):
    paramiko = pytest.importorskip("paramiko")
    ssh = _Ssh([b"ng-sudo ro", b"ot\nng-arch x86_64\nng-end\n"])
    monkeypatch.setattr(paramiko, "SSHClient", lambda: ssh)
    s = sp.check("lab-1", "root", 2222, password="pw")
    assert s.complete and s.sudo and s.host == "lab-1"
    assert (ssh.login["port"], ssh.login["password"]) == (2222, "pw")
    assert ssh.closed == 2          # the command and the connection
    # Silent for good: what there is counts, after the limit.
    ssh = _Ssh([b"ng-sudo root\n"])
    monkeypatch.setattr(sp, "PROBE_LIMIT", 0.1)
    s = sp.check("lab-1", "root", key_path="/k")
    assert s.sudo and not s.complete and ssh.login["key_filename"] == "/k"
    ssh = _Ssh(refuse=OSError("Connection refused"))
    with pytest.raises(sp.ProbeError, match="Can't log in to lab@lab-1:22: Connection refused"):
        sp.check("lab-1", "lab", password="x")
    assert ssh.closed == 1
