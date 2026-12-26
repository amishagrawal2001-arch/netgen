"""install_ostg_complete.py: what it says about DPDK at the end.

An install without --no-dpdk ended with "installation completed successfully!"
although DPDK was not installed. The commands run in a real shell here, with
stand-ins for the programs that would change the computer.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

import install_ostg_complete as ioc

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="needs a shell")


class Installer(ioc.NetgenInstaller):
    def __init__(self, tmp: Path, monkeypatch, **options):
        self.tmp, self.lines, self.commands = tmp, [], []
        self.bin = tmp / "bin"
        self.bin.mkdir()
        self.dpdk_log = tmp / "netgen-install-dpdk.log"
        monkeypatch.setattr(ioc, "INSTALL_DIR", str(tmp / "netgen"))
        monkeypatch.setattr(ioc.NetgenInstaller, "setup_logging", lambda self: None)
        monkeypatch.setattr(ioc.NetgenInstaller, "_detect_system", lambda self: {
            "os": "linux", "distro": "ubuntu", "package_manager": "apt", "python_cmd": "python3"})
        super().__init__(**options)
        # "timeout --kill-after=60 5400 env …": not on every computer.
        self.tool("timeout", 'shift 2; exec "$@"')
        self.tool("systemctl", "echo active")

    def tool(self, name, body):
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def dpdk_script(self, body):
        path = Path(ioc.INSTALL_DIR) / "resources/dpdk/install_dpdk.sh"
        path.parent.mkdir(parents=True)
        path.write_text(body + "\n")

    def log(self, message, level="INFO"):
        self.lines.append((level, message))

    def run_command(self, command, check=True, capture_output=False, timeout=None):
        self.commands.append(command)
        command = command.replace("/var/log/netgen-install-dpdk.log", str(self.dpdk_log))
        return subprocess.run(command, shell=True, check=check, capture_output=capture_output,
                              text=True, timeout=timeout, cwd=self.tmp,
                              env={**os.environ, "PATH": f"{self.bin}:/usr/bin:/bin"})

    def install_local(self):
        self.install_dpdk_runtime()

    @property
    def text(self):
        return "\n".join(m for _, m in self.lines)

    @property
    def warnings(self):
        return [m for level, m in self.lines if level != "INFO"]


@pytest.fixture
def installer(tmp_path, monkeypatch):
    return lambda **options: Installer(tmp_path, monkeypatch, **options)


def test_dpdk_installed(installer, capfd):
    it = installer()
    it.dpdk_script('echo "args=$* auto=$AUTO_MODE"; echo "DPDK-RESULT ok reason="')
    it.run()
    assert "completed successfully!" in it.text and "✓ DPDK is installed" in it.text
    assert it.warnings == []
    # In the log window while it runs, and complete in its own file.
    assert "args=--auto --with-rdma auto=1" in capfd.readouterr().out
    assert "args=--auto --with-rdma auto=1" in it.dpdk_log.read_text()


@pytest.mark.parametrize("state, reason", [
    ("failed", "It stopped at: Step 5. This command ended with code 1: ninja"),
    ("no-internet", "This server has no internet access.")])
def test_a_failed_dpdk_step_is_no_plain_success(installer, state, reason):
    it = installer()
    it.dpdk_script(f"echo 'DPDK-RESULT {state} reason={reason}'; exit 1")
    it.run()
    assert "successfully" not in it.text
    assert "installation completed, but without DPDK" in it.text
    end = it.text[it.text.index("Next steps"):]
    assert f"DPDK is NOT installed: {reason}" in end
    # Typed in as it is, it must not ask about boot settings or cards.
    assert "resources/dpdk/install_dpdk.sh --auto" in end


def test_a_script_that_ends_without_a_word(installer):
    """What happened: 'clear' failed without a terminal."""
    it = installer()
    it.dpdk_script("set -e; false")
    it.run()
    assert it.dpdk_result[0] == "failed"
    assert "without a result" in it.text and "successfully" not in it.text


def test_a_dpdk_step_that_takes_too_long_does_not_end_the_install(installer):
    it = installer()
    it.dpdk_script("true")
    real = it.run_command

    def slow(command, **kw):
        if command.startswith("timeout "):
            raise subprocess.TimeoutExpired(command, kw["timeout"])
        return real(command, **kw)
    it.run_command = slow
    it.run()
    assert "DPDK is NOT installed: The DPDK installation took longer than 90 minutes" in it.text


def test_the_script_is_missing(installer):
    it = installer()
    it.run()
    assert "DPDK is NOT installed: The script" in it.text


def test_no_dpdk_was_asked_for(installer):
    it = installer(install_dpdk=False)
    it.dpdk_script("touch ran")
    it.run()
    assert "completed successfully!" in it.text and it.warnings == []
    assert "DPDK is NOT installed: The install was started with --no-dpdk." in it.text
    assert not (it.tmp / "ran").exists()


def test_only_the_packages(installer):
    it = installer(skip_dpdk_build=True)
    it.dpdk_script('echo "skip=$SKIP_BUILD"; echo "DPDK-RESULT skipped reason=DPDK was not built."; exit 4')
    it.run()
    assert "skip=1" in it.dpdk_log.read_text()
    assert "completed successfully!" in it.text and it.warnings == []
    assert "started with --skip-dpdk-build. DPDK was not built." in it.text


@pytest.mark.parametrize("state, reason", [
    ("no-internet", "This server has no internet access, and DPDK needs packages that are not here: meson."),
    ("failed", "An earlier package install on this server was cut off.")])
def test_only_the_packages_but_they_are_missing(installer, state, reason):
    """It said 'the packages were handled' and 'completed successfully'."""
    it = installer(skip_dpdk_build=True)
    it.dpdk_script(f"echo 'DPDK-RESULT {state} reason={reason}'; exit 3")
    it.run()
    assert "successfully" not in it.text and "but without DPDK" in it.text
    assert f"DPDK is not installed: {reason}" in it.warnings


def test_a_card_that_dpdk_can_not_use_is_named(installer):
    it = installer()
    it.dpdk_script("echo 'DPDK-RESULT ok reason=Set up RDMA first.'")
    it.run()
    assert "✓ DPDK is installed" in it.text
    assert [w.strip() for w in it.warnings] == ["Set up RDMA first."]


# ── other wrong lines ───────────────────────────────────────────────


def test_pip_gets_the_versions(installer, monkeypatch):
    """Without quotes the shell wrote files named '=1.24.0'."""
    it = installer()
    it.tool("pip3", f'printf "%s\\n" "$@" >> "{it.tmp}/pip-args"')
    monkeypatch.setattr(it, "_detect_pep668_break_flag", lambda: "")
    it.install_ai_dependencies()
    args = (it.tmp / "pip-args").read_text().split()
    assert "numpy>=1.24.0" in args and "pandas>=2.0.0" in args
    assert [p.name for p in it.tmp.iterdir() if p.name.startswith("=")] == []


def test_a_slow_model_is_not_a_failed_ollama(installer):
    it = installer()
    it.tool("ollama", 'case "$1" in list) echo NAME;; pull) echo "$2" >> pulled;; *) echo 0.5;; esac')
    real = it.run_command

    def slow(command, **kw):
        if "pull llama3.2" in command:
            raise subprocess.TimeoutExpired(command, 600)
        return real(command, **kw)
    it.run_command = slow
    it.install_ollama()
    assert "Failed to install Ollama" not in it.text and it.warnings == []
    assert "llama3.2:latest was not downloaded within 10 minutes" in it.text
    assert "all-minilm:latest" in (it.tmp / "pulled").read_text(), "the next one is still tried"


def test_services_that_are_off_on_purpose_are_no_warning(installer):
    it = installer()
    it.tool("systemctl", 'case "$2" in netgen-server.service|netgen-cleanup.timer) echo enabled;; '
                         '*) echo disabled; exit 1;; esac')
    it.tool("which", "exit 0")
    it.tool("docker", f'echo "{ioc.DOCKER_IMAGE}"')
    it.verify_installation()
    assert it.warnings == []


def test_a_broken_package_source_is_no_warning(installer, monkeypatch):
    it = installer()
    it.tool("apt-get", "exit 100")
    it.tool("apt-cache", "exit 0")
    monkeypatch.setattr(it, "_preconfigure_packages", lambda: None)
    monkeypatch.setattr(it, "_fix_apt_gpg_keys", lambda: None)
    monkeypatch.setattr(it, "_apt_install", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
    it._install_apt_packages()
    assert it.warnings == []
    assert "package sources did not answer" in it.text


def test_a_test_container_without_internet_is_no_warning(installer):
    it = installer()
    it.docker_frr_available = True
    it.tool("sleep", "exit 0")
    it.tool("docker", 'case "$*" in *ping*) exit 1;; *pgrep*) exit 1;; esac')
    it.test_frr_functionality()
    assert it.warnings == []
    it.lines.clear()
    it.tool("docker", 'case "$*" in *exec*) exit 1;; esac')
    it.test_frr_functionality()
    assert any("FRR" in w for w in it.warnings), "a dead FRR is still a warning"
