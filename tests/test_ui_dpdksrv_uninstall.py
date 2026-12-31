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
            server.path(f"/etc/systemd/system/{cmd[-1]}").exists()
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(mod.subprocess, "run", run)
    monkeypatch.setattr(mod.os, "geteuid", lambda: 0)
    monkeypatch.setattr(mod, "Path", lambda p: server.path(p) if str(p)
                        .startswith(("/etc", "/var", "/usr", "/opt/")) else Path(p))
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
    ours = [] if more else ["/etc/netgen/rdma-test-ifaces.json"]
    assert uninstall.left() == [
        "/etc/default/grub", "/etc/fstab", *ours,
        "/etc/sysctl.d/50-others.conf", "/usr/local/bin/tx_worker"]
    assert ["systemctl", "disable", UNIT] in uninstall.ran
    for word in ("server is rebooted", "/etc/default/grub", "/etc/fstab",
                 "tx_worker"):
        assert word in uninstall.said.split("This stays on the server:")[1]


def test_a_server_without_dpdk_hears_nothing_about_it(uninstall):
    uninstall.write("/etc/default/grub", '#GRUB_CMDLINE_LINUX="iommu=pt"\n')
    uninstall()
    assert uninstall.ran == [] and "stays on the server" not in uninstall.said


STATE = ("/var/lib/netgen-server/admin-actions.jsonl",
         "/var/lib/netgen-server/upgrade/tmp1/new.whl",
         "/var/log/netgen-install.log", "/var/log/netgen-install-dpdk.log.1",
         "/var/log/netgen-auto-install.log", "/var/log/netgen-upgrade.log",
         "/etc/netgen/rdma-test-ifaces.json",
         "/etc/systemd/system/netgen-server.service.d/10-netgen-rlimits.conf",
         "/etc/systemd/system/netgen-server.service.d/50-netgen-workdir-safe.conf",
         "/etc/systemd/system/netgen-server.service.d/netgen-caps.conf")


def test_purge_leaves_nothing_of_netgen(uninstall, tmp_path):
    for name in STATE:
        uninstall.write(name, "x")
    uninstall.write("/var/log/syslog", "x")
    uninstall.path("/opt").mkdir()
    uninstall.path("/opt/netgen").symlink_to(tmp_path / "netgen-server")
    uninstall.path("/opt/OSTG").symlink_to(tmp_path / "netgen-server/share/netgen")
    uninstall("--purge")
    assert uninstall.left() == ["/var/log/syslog"]
    for name in ("/opt/netgen", "/opt/OSTG"):
        assert not uninstall.path(name).is_symlink()
    for name in ("/etc/netgen", "/var/lib/netgen-server",
                 "/etc/systemd/system/netgen-server.service.d"):
        assert not uninstall.path(name).exists()
    assert "stays on the server" not in uninstall.said


def test_purge_keeps_what_the_operator_put_there(uninstall):
    mine = ["/etc/netgen/auth.env", "/etc/netgen/license.jwt",
            "/etc/systemd/system/netgen-server.service.d/auth.conf"]
    for name in (*STATE, *mine):
        uninstall.write(name, "x")
    uninstall.path("/opt").mkdir()
    uninstall.path("/opt/netgen").symlink_to("/srv/something-else")
    uninstall("--purge")
    assert uninstall.left() == mine
    assert uninstall.path("/opt/netgen").is_symlink()
    said = uninstall.said.split("This stays on the server:")[1]
    for word in ("auth.env", "license.jwt", "auth.conf"):
        assert word in said


def test_without_purge_the_state_stays(uninstall):
    for name in STATE:
        uninstall.write(name, "x")
    uninstall()
    assert uninstall.left() == sorted(STATE)


def test_purge_takes_every_file_that_netgen_writes_there():
    """A new log or state file needs a line in netgen-uninstall."""
    places = [REPO / "run_tgen_server.py", REPO / "install_ostg_complete.py",
              *(REPO / "utils").glob("*.py"),
              *(REPO / "scripts/tarball").glob("netgen-*")]
    text = "\n".join(p.read_text(encoding="utf-8") for p in places)
    uninstaller = (REPO / "scripts/tarball/netgen-uninstall").read_text(
        encoding="utf-8")
    logs = set(re.findall(r"/var/log/((?:netgen|ostg)[\w-]*\.log)", text))
    assert len(logs) >= 4
    assert [n for n in sorted(logs) if n not in uninstaller] == []
    drop_ins = set(re.findall(r"netgen-server\.service\.d/(\S*netgen\S*\.conf)", text))
    assert len(drop_ins) >= 3
    assert [n for n in sorted(drop_ins) if n not in uninstaller] == []


TELEMETRY = ("/opt/netgen-telemetry/bin/telegraf", "/etc/netgen-telemetry/settings.json",
             "/var/lib/netgen-telemetry/prometheus/01/chunks",
             "/var/tmp/netgen-telemetry-files/telegraf.tar.gz")
SERVICES = ("netgen-telegraf.service", "netgen-prometheus.service")


def _with_telemetry(uninstall):
    for name in TELEMETRY:
        uninstall.write(name, "x")
    for name in SERVICES:
        uninstall.write(f"/etc/systemd/system/{name}")
    uninstall.write("/etc/netgen/metrics-token", "x")
    uninstall.write("/etc/passwd", "root:x:0:0\nnetgen-telemetry:x:998:998\n")


def test_telemetry_only_stops_and_says_so(uninstall):
    _with_telemetry(uninstall)
    uninstall()
    assert ["systemctl", "disable", "--now", *SERVICES] in uninstall.ran
    assert set(TELEMETRY) <= set(uninstall.left())
    assert "Telemetry with all that it stored" in uninstall.said.split(
        "This stays on the server:")[1]


def test_purge_takes_the_converter_for_language_models(uninstall):
    from utils import model_folders
    uninstall.write(f"{model_folders.CONVERTER}/0123456789ab/ready", "x")
    uninstall("--purge")
    assert not uninstall.path(model_folders.CONVERTER).exists()


def test_purge_takes_telemetry_with_its_passwords(uninstall):
    from utils import telemetry
    assert {telemetry.COLLECTOR, telemetry.DATABASE} == set(SERVICES)
    _with_telemetry(uninstall)
    uninstall("--purge")
    assert uninstall.left() == ["/etc/passwd"]
    assert ["userdel", telemetry.USER] in uninstall.ran
    for tree in (telemetry.PROGRAMS, telemetry.SETTINGS, telemetry.DATA, telemetry.BROUGHT,
                 "/etc/netgen"):
        assert not uninstall.path(tree).exists()
    assert "stays on the server" not in uninstall.said
