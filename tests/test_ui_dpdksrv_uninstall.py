"""netgen-uninstall ends what DPDK gets at every start of the server."""
import importlib.machinery
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from utils import hugepages

REPO = Path(__file__).resolve().parents[1]
UNIT = "netgen-dpdk-rebind.service"


def written():
    """Every file for the next start that the DPDK part writes. A new one
    needs a line in netgen-uninstall."""
    server = (REPO / "run_tgen_server.py").read_text(encoding="utf-8")
    install = (REPO / "resources/dpdk/install_dpdk.sh").read_text(
        encoding="utf-8")
    files = {hugepages.SYSCTL_FILE, hugepages.TMPFILES_FILE}
    files |= set(re.findall(r'^_DPDK_\w+ = "(/[^"]+)"$', server, re.M))
    files |= set(re.findall(
        r"/etc/(?:modules-load|sysctl|tmpfiles)\.d/netgen-(?:dpdk|vfio|huge)"
        r"[\w-]*\.conf", server + install))
    assert len(files) >= 7
    return files


@pytest.fixture
def uninstall(tmp_path, monkeypatch, caplog):
    """Runs it on a pretend server. `.write(path, text)`, `.said`, `.ran`."""
    loader = importlib.machinery.SourceFileLoader(
        "netgen_uninstall_dpdk", str(REPO / "scripts/tarball/netgen-uninstall"))
    mod = importlib.util.module_from_spec(
        importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)

    class Server:
        root, ran = tmp_path / "root", []

        def path(self, name):
            return self.root / str(name).lstrip("/")

        def write(self, name, text=""):
            self.path(name).parent.mkdir(parents=True, exist_ok=True)
            self.path(name).write_text(text)

        def left(self):
            return sorted("/" + str(p.relative_to(self.root))
                          for p in self.root.rglob("*") if p.is_file())

        def __call__(self, *more):
            tree = tmp_path / "netgen-server"
            tree.mkdir(exist_ok=True)
            monkeypatch.setattr(sys, "argv", [
                "netgen-uninstall", "--install-root", str(tree), *more])
            caplog.clear()
            with caplog.at_level("INFO"):
                assert mod.main() == 0
            self.said = caplog.text

    server = Server()
    server.root.mkdir()

    def run(cmd, **_k):
        server.ran.append(cmd)
        # The unit has to be there while systemctl disables it.
        assert cmd[1] != "disable" or \
            server.path(f"/etc/systemd/system/{cmd[2]}").exists()
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(mod.subprocess, "run", run)
    monkeypatch.setattr(mod.os, "geteuid", lambda: 0)
    monkeypatch.setattr(mod, "Path", lambda p: server.path(p) if str(p)
                        .startswith(("/etc", "/var", "/usr")) else Path(p))
    monkeypatch.setattr(mod, "SYSTEMD_UNIT_PATH", server.path(
        "/etc/systemd/system/netgen-server.service"))
    return server


@pytest.mark.parametrize("more", [(), ("--purge",)])
def test_no_card_is_taken_at_the_next_start(uninstall, more):
    for name in written():
        uninstall.write(name, "x")
    uninstall.write("/etc/sysctl.d/50-others.conf", "vm.nr_hugepages=8\n")
    uninstall.write("/etc/netgen/rdma-test-ifaces.json", json.dumps({}))
    uninstall.write("/etc/default/grub",
                    'GRUB_CMDLINE_LINUX="intel_iommu=on iommu=pt"\n')
    uninstall.write("/etc/fstab", "nodev /mnt/huge hugetlbfs defaults 0 0\n")
    uninstall.write("/usr/local/bin/tx_worker")
    uninstall(*more)
    assert uninstall.left() == [
        "/etc/default/grub", "/etc/fstab", "/etc/netgen/rdma-test-ifaces.json",
        "/etc/sysctl.d/50-others.conf", "/usr/local/bin/tx_worker"]
    assert ["systemctl", "disable", UNIT] in uninstall.ran
    for word in ("server is rebooted", "/etc/default/grub", "/etc/fstab",
                 "tx_worker"):
        assert word in uninstall.said.split("This stays on the server:")[1]


def test_a_server_without_dpdk_hears_nothing_about_it(uninstall):
    uninstall.write("/etc/default/grub", '#GRUB_CMDLINE_LINUX="iommu=pt"\n')
    uninstall()
    assert uninstall.ran == [] and "stays on the server" not in uninstall.said
