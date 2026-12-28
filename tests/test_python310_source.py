"""The installer of a bare wheel gets Python 3.10 from ppa:deadsnakes.

A server had an IPv6 address but no way out with it: add-apt-repository
waited two minutes for each address of Launchpad, and the last line in the log
was about something else."""
import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def installer(tmp_path, monkeypatch):
    """The real methods. The commands run in a shell where the programs are
    stand-ins, and /etc is a directory of the test."""
    spec = importlib.util.spec_from_file_location(
        "old_installer", ROOT / "install_ostg_complete.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    cls = next(c for c in vars(mod).values()
               if isinstance(c, type) and hasattr(c, "_add_python310_source"))
    it = cls.__new__(cls)
    it.system_info = {"distro": "ubuntu", "package_manager": "apt"}
    it.said, it.ran, it.programs = [], [], {"apt-get": "exit 0"}
    it.log = lambda message, level="INFO": it.said.append((level, message))
    it.etc = tmp_path / "etc"
    (it.etc / "apt/sources.list.d").mkdir(parents=True)
    (it.etc / "os-release").write_text("ID=ubuntu\nVERSION_CODENAME=resolute\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    def run(command, check=True, capture_output=False, timeout=None):
        it.ran.append(command)
        for name, body in it.programs.items():
            (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
            (bin_dir / name).chmod(0o755)
        return subprocess.run(
            command.replace("/etc/", f"{it.etc}/").replace("/tmp/.netgen", f"{tmp_path}/k"),
            shell=True, check=check, capture_output=True, text=True,
            env={"PATH": f"{bin_dir}:{os.environ['PATH']}"})
    it.run_command = run
    return it


def _sources(it):
    return {p.name: p.read_text() for p in (it.etc / "apt/sources.list.d").iterdir()}


def test_the_step_is_named_and_has_an_end(installer):
    installer.programs["timeout"] = "exit 0"
    installer._add_python310_source()
    assert installer.ran == ["timeout 60 add-apt-repository -y -n ppa:deadsnakes/ppa"]
    assert "ppa:deadsnakes" in installer.said[0][1]


def test_without_launchpad_the_source_is_written_directly(installer, tmp_path):
    installer.programs.update({
        "timeout": "exit 124",
        # curl -fsSL URL -o FILE, gpg ... -o KEYRING FILE
        "curl": f'echo "$2" > {tmp_path}/url; echo key > "$4"',
        "gpg": 'while [ "$1" != -o ]; do shift; done; cp "$3" "$2"'})
    (installer.etc / "apt/sources.list.d/deadsnakes-ubuntu-ppa-resolute.sources").write_text("half")
    installer._add_python310_source()
    assert _sources(installer) == {"deadsnakes-ubuntu-ppa.list": (
        f"deb [signed-by={installer.etc}/apt/keyrings/deadsnakes.gpg] "
        "https://ppa.launchpadcontent.net/deadsnakes/ppa/ubuntu resolute main\n")}
    assert (installer.etc / "apt/keyrings/deadsnakes.gpg").read_text() == "key\n"
    # The whole fingerprint: a short one can belong to another key.
    assert (tmp_path / "url").read_text().strip().endswith(
        "op=get&search=0xF23C5A6CF475977595C89F51BA6932366A755776")
    assert all(level == "INFO" for level, _ in installer.said)  # nothing is wrong


def test_no_ubuntu_source_on_another_system(installer):
    installer.programs["timeout"] = "exit 1"
    installer.system_info["distro"] = "debian"
    with pytest.raises(subprocess.CalledProcessError):
        installer._add_python310_source()
    assert _sources(installer) == {}


@pytest.mark.parametrize("there", [True, False])
def test_an_optional_package_leaves_no_error_line(installer, there):
    """"E: Unable to locate package libmlx5-dev" was quoted as the reason when
    the install failed at something else."""
    installer.programs["apt-cache"] = f'echo "  Candidate: {"61.0" if there else "(none)"}"'
    asked = []
    installer._wait_for_apt_lock = lambda: None
    installer._apt_install = lambda packages, check=True: asked.append(packages) or \
        subprocess.CompletedProcess("", 0)
    installer._install_rdma_userspace()
    assert asked == ["perftest rdma-core libibverbs-dev"] + ["libmlx5-dev"] * there
    assert any("skipping" in m for _, m in installer.said) is not there
