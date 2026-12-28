"""A pretend Linux host for the admin console tests.

Every command the server starts is answered from a table and recorded;
an unknown one fails the test, so nothing real is ever run.
"""
import json
import os
import shutil
import subprocess
import tempfile
from types import SimpleNamespace

import pytest

# The server opens its databases when it is imported.
os.environ.setdefault(
    "NETGEN_DB_PATH",
    os.path.join(tempfile.mkdtemp(prefix="netgen-admin-tests-"), "device.db"))

PAGE = {"Origin": "http://localhost", "Host": "localhost"}


class Host:
    """`ip`, `systemctl` and friends of a server with these cards:

    eno1     0000:01:00.0  tg3    management: default route, caller
    ens2f0   0000:2b:00.0  ice    test card
    """

    def __init__(self, tmp_path):
        self.root = tmp_path
        self.commands = []      # everything run or started
        self.default4 = "default via 10.0.0.1 dev eno1 proto static\n"
        self.default6 = ""
        self.table = ""         # the other routes, IPv4 and IPv6
        self.routes = {"10.9.9.9": "eno1"}   # caller's address -> card
        self.addresses = {"10.0.0.5/24": "eno1"}
        self.other_names = {"enp1s0f0": "eno1",    # what `ip a` calls altname
                            "enp43s0f0": "ens2f0"}
        self.ip_broken = False
        self.vfio_works = True
        self.gives_back = "ice"     # the driver after an unbind
        self.answers = []       # (predicate, returncode, stdout[, stderr])
        self.net = tmp_path / "net"
        self.pci = tmp_path / "pci"
        for name, pci, driver in (("eno1", "0000:01:00.0", "tg3"),
                                  ("ens2f0", "0000:2b:00.0", "ice")):
            self.card(name, pci, driver)

    def pci_device(self, pci, driver="", behind=""):
        """A device in the tree below /sys/devices, linked as Linux does it.
        ``behind``: the PCI bridge that it sits below."""
        folder = self.root / "devices/pci0000:00" / behind / pci
        folder.mkdir(parents=True, exist_ok=True)
        self.pci.mkdir(exist_ok=True)
        if not (self.pci / pci).exists():
            (self.pci / pci).symlink_to(folder)
        (folder / "class").write_text("0x020000\n")
        (folder / "vendor").write_text("0x8086\n")
        self.give(pci, driver)
        return folder

    def give(self, pci, driver):
        """This driver has the PCI device now."""
        link = self.pci / pci / "driver"
        if link.is_symlink():
            link.unlink()
        if driver:
            (self.root / "drivers" / driver).mkdir(parents=True,
                                                   exist_ok=True)
            link.symlink_to(self.root / "drivers" / driver)

    def card(self, name, pci, driver, below="", behind=""):
        """``below``: "virtio0" for the card of a virtual machine, whose
        name is one level further down."""
        device = self.pci_device(pci, driver, behind) / below
        (device / "net" / name).mkdir(parents=True)
        (device / "net" / name / "device").symlink_to(device)
        self.net.mkdir(exist_ok=True)
        (self.net / name).symlink_to(device / "net" / name)

    def bind_to_dpdk(self, name, pci):
        """Linux has no name for a card that DPDK owns."""
        shutil.rmtree((self.net / name).resolve())
        (self.net / name).unlink()
        self.give(pci, "vfio-pci")

    def on_top(self, name, *below, kind=""):
        """``kind``: what Linux calls it, "vlan", "bond" or "bridge"."""
        (self.net / name).mkdir()
        (self.net / name / "uevent").write_text(
            f"DEVTYPE={kind}\n" if kind else "")
        for lower in below:
            (self.net / name / f"lower_{lower}").mkdir()
            (self.net / lower / f"upper_{name}").mkdir()

    def run(self, cmd, **_kw):
        cmd = [str(c) for c in cmd]
        self.commands.append(cmd)
        for predicate, code, out, *err in self.answers:
            if predicate(cmd):
                if cmd[1:2] == ["bind"] and not code and self.vfio_works:
                    self.give(cmd[2], "vfio-pci")
                if cmd[1:2] == ["unbind"] and not code:
                    self.give(cmd[2], self.gives_back)
                return SimpleNamespace(returncode=code, stdout=out,
                                       stderr="".join(err))
        if cmd[0] == "ip" and self.ip_broken:
            return SimpleNamespace(returncode=1, stdout="", stderr="broken")
        text = " ".join(cmd)
        if text == "ip -o route show default":
            out = self.default4
        elif text == "ip -6 -o route show default":
            out = self.default6
        elif text in ("ip -4 -o route show", "ip -6 -o route show"):
            six = cmd[1] == "-6"
            out = (self.default6 if six else self.default4) + "".join(
                line for line in self.table.splitlines(True)
                if (":" in line.split()[0]) == six)
        elif text.startswith("ip -o route get "):
            card = self.routes.get(cmd[-1])
            if not card:
                return SimpleNamespace(returncode=2, stdout="",
                                       stderr="Network is unreachable")
            out = f"{cmd[-1]} via 10.0.0.1 dev {card} src 10.0.0.5 uid 0\n"
        elif text.startswith("ip -o link show dev "):
            name = self.other_names.get(cmd[-1], cmd[-1])
            if not (self.net / name).is_dir():
                return SimpleNamespace(
                    returncode=1, stdout="",
                    stderr=f'Device "{cmd[-1]}" does not exist.\n')
            out = f"2: {name}: <BROADCAST,UP> mtu 1500 qdisc mq state UP\n"
        elif text == "ip -o addr show":
            out = "".join(f"2: {card}    inet {addr} brd x scope global\n"
                          for addr, card in self.addresses.items())
        elif text.startswith("ip link set dev ") and cmd[5] == "mtu":
            (self.net / cmd[4] / "mtu").write_text(cmd[6] + "\n")
            out = ""
        elif text.startswith("ip addr add "):
            assert (self.net / cmd[5]).is_dir()
            self.addresses[cmd[3]] = cmd[5]
            out = ""
        else:
            raise AssertionError(f"unexpected command: {text}")
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    def answer(self, *start, code=0, out="", err=""):
        """Answer commands that begin with these words."""
        start = list(start)
        self.answers.insert(
            0, (lambda cmd: cmd[:len(start)] == start, code, out, err))

    def popen(self, cmd, **_kw):
        program = SimpleNamespace(pid=4711, poll=lambda: None,
                                  wait=lambda timeout=None: 0,
                                  terminate=lambda: None, kill=lambda: None)

        def communicate(timeout=None):
            done = subprocess.run(cmd, timeout=timeout)
            program.returncode = done.returncode
            return done.stdout, done.stderr
        if str(cmd[0]).endswith("dpdk_bind.sh"):
            program.communicate = communicate   # the server waits for it
        else:
            self.commands.append([str(c) for c in cmd])
        return program

    def ran(self, *words):
        """Commands that contain all of these words."""
        return [c for c in self.commands
                if all(any(w in part for part in c) for w in words)]


class Streams:
    def __init__(self):
        self.rows = []

    def get_stream_stats(self):
        return list(self.rows)


def pretend_files(monkeypatch, tmp_path, srv):
    """Where utils/admin_status.py looks: below tmp_path, and no Docker."""
    try:
        from utils import admin_status
    except ImportError:
        return      # the tests also run on the version before it
    for name, path in vars(admin_status).items():
        if name.isupper() and str(path).startswith("/"):
            monkeypatch.setattr(admin_status, name, f"{tmp_path}/root{path}")
    (tmp_path / "root" / "run").mkdir(parents=True)

    def no_docker():
        raise ConnectionError("Docker is not here")
    monkeypatch.setattr(admin_status, "_docker_client", no_docker)
    monkeypatch.setattr(admin_status, "_docker_root", None)
    monkeypatch.setattr(srv, "_ADMIN_CHECKS", admin_status.Checks())
    monkeypatch.setattr(srv, "_NETGEN_BUILD", {})


@pytest.fixture
def server(monkeypatch, tmp_path):
    """run_tgen_server on the pretend host; `server.host` is the host."""
    import run_tgen_server as srv
    from utils import dpdk_bind_safety, dpdk_orphans, dpdk_tx_worker

    host = Host(tmp_path)
    streams = Streams()
    monkeypatch.setattr(subprocess, "run", host.run)
    monkeypatch.setattr(subprocess, "Popen", host.popen)

    def killpg(pid, sig):
        """The process ids here are invented; never signal a real one."""
        host.commands.append(["killpg", str(pid), str(int(sig))])
        raise ProcessLookupError
    monkeypatch.setattr(os, "killpg", killpg)
    monkeypatch.delenv("SSH_CLIENT", raising=False)
    monkeypatch.setattr(dpdk_bind_safety, "SYS_NET", str(host.net))
    monkeypatch.setattr(dpdk_bind_safety, "SYS_PCI", str(host.pci))
    monkeypatch.setattr(dpdk_bind_safety, "IF_INET6", str(tmp_path))
    monkeypatch.setattr(dpdk_orphans, "find_dpdk_workers", lambda **_k: [])
    monkeypatch.setattr(srv, "stream_tracker", streams)
    monkeypatch.setattr(srv.device_db, "get_all_devices",
                        lambda status_filter=None, **k: [
                            d for d in host.devices if status_filter in
                            (None, d.get("status", status_filter))])
    host.devices = []
    monkeypatch.setattr(srv, "_SYS_PCI_DEVICES", str(host.pci), raising=False)

    script = tmp_path / "dpdk_bind.sh"
    script.write_text("")
    monkeypatch.setattr(srv, "_resolve_dpdk_bind_script", lambda: str(script))
    monkeypatch.setattr(srv, "_maybe_sudo", lambda cmd: cmd)
    host.answer(str(script), out="done")

    state = tmp_path / "state"
    state.mkdir()
    for name, file in (("_ADMIN_BIND_HISTORY_PATH", "bind_history.json"),
                       ("_ADMIN_BIND_HISTORY_FALLBACK", "bind_fallback.json"),
                       ("_DPDK_BIND_REGISTRY", "dpdk-interfaces.json"),
                       ("_ADMIN_INSTALL_STATE_FILE", "install-state.json"),
                       ("_ADMIN_UPGRADE_STATE_FILE", "upgrade-state.json"),
                       ("_UPGRADE_UPLOAD_DIR", "upgrade"),
                       ("_ADMIN_ACTIONS_FILE", "actions.jsonl")):
        if hasattr(srv, name):
            monkeypatch.setattr(srv, name, str(state / file))
    monkeypatch.setattr(dpdk_tx_worker, "BIND_HISTORIES", tuple(
        str(state / file) for file in ("bind_history.json", "bind_fallback.json")))
    monkeypatch.setattr(dpdk_tx_worker, "BIND_REGISTRY",
                        str(state / "dpdk-interfaces.json"))
    monkeypatch.setattr(srv, "_SET_UP_WAIT", 0, raising=False)
    monkeypatch.setattr(srv, "_ensure_dpdk_rebind_unit_installed",
                        lambda: True)
    monkeypatch.setattr(srv, "_local_ollama", lambda: {}, raising=False)
    # The pretend upgrades never end, so nothing waits for them.
    watch_upgrade = getattr(srv, "_watch_upgrade", None)
    monkeypatch.setattr(srv, "_watch_upgrade", lambda: None, raising=False)
    pretend_files(monkeypatch, tmp_path, srv)
    for kind in ("_ADMIN_INSTALL_STATE", "_ADMIN_INSTALL_RDMA_STATE",
                 "_ADMIN_UPGRADE_STATE", "_ADMIN_PACKAGE_STATE"):
        if not hasattr(srv, kind):
            continue
        saved = dict(getattr(srv, kind))
        monkeypatch.setattr(srv, kind, {k: None for k in saved})
    monkeypatch.setattr(srv, "_ADMIN_INSTALL_TOOL_STATES", {
        kind: dict.fromkeys(state) for kind, state in
        getattr(srv, "_ADMIN_INSTALL_TOOL_STATES", {}).items()}, raising=False)

    return SimpleNamespace(srv=srv, host=host, streams=streams, state=state,
                           script=str(script), watch_upgrade=watch_upgrade,
                           client=srv.app.test_client())


def saved_binds(server):
    try:
        with open(server.srv._DPDK_BIND_REGISTRY) as f:
            return json.load(f)["binds"]
    except OSError:
        return []
