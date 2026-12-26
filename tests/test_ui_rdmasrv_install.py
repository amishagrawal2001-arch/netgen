"""Installing the RDMA tools: a slow mirror must not leave packages half
installed, and an opensm that was there before stays as it was."""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

os.environ.setdefault("NETGEN_DB_PATH", os.path.join(tempfile.mkdtemp(), "n.db"))

from utils import admin_status, system_deps

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def apt(monkeypatch):
    """The commands that were run; ``apt.answer`` decides what they do."""
    class Apt:
        calls = []
        answer = staticmethod(lambda cmd: 0)

    def run(cmd, timeout=None, **_kw):
        Apt.calls.append((cmd, timeout))
        said = Apt.answer(cmd)
        if isinstance(said, BaseException):
            raise said
        code, text = said if isinstance(said, tuple) else (said, "")
        return subprocess.CompletedProcess(cmd, code, "", text)

    Apt.calls = []
    monkeypatch.setattr(system_deps, "last_problem", "")
    monkeypatch.setattr(system_deps, "half_installed", False)
    monkeypatch.setattr(system_deps, "_log", lambda *a: None)
    monkeypatch.setattr(system_deps, "_perftest_installed", lambda: True)
    monkeypatch.setattr(system_deps.subprocess, "run", run)
    return Apt


def _kind(cmd):
    return ("update" if "update" in cmd else
            "download" if "--download-only" in cmd else "install")


def test_only_the_download_has_a_short_limit(apt):
    system_deps._install_packages("apt")
    limits = {_kind(cmd): timeout for cmd, timeout in apt.calls}
    assert list(limits) == ["update", "download", "install"]
    assert limits["download"] <= 600
    assert limits["install"] >= 1800
    assert system_deps.last_problem == ""


def test_a_slow_mirror_changes_nothing(apt):
    apt.answer = lambda cmd: (subprocess.TimeoutExpired(cmd, 1)
                              if _kind(cmd) == "download" else 0)
    system_deps._install_packages("apt")
    assert "install" not in [_kind(cmd) for cmd, _ in apt.calls]
    assert "Nothing was installed" in system_deps.last_problem
    assert not system_deps.half_installed


@pytest.mark.parametrize("answer", [
    subprocess.TimeoutExpired("apt-get", 1),
    (100, "E: dpkg was interrupted, you must manually run 'sudo dpkg --configure -a'"),
    (-9, ""),
])
def test_an_install_that_was_cut_off_names_the_way_out(apt, answer):
    apt.answer = lambda cmd: answer if _kind(cmd) == "install" else 0
    system_deps._install_packages("apt")
    assert "dpkg --configure -a" in system_deps.last_problem
    assert system_deps.half_installed


@pytest.mark.parametrize("pm", ["dnf", "yum", "zypper", "apk"])
def test_the_other_package_managers(apt, pm):
    system_deps._install_packages(pm)
    kinds = ["download" if any("download" in word for word in cmd) else "install"
             for cmd, _ in apt.calls]
    assert kinds == (["install"] if pm == "apk" else ["download", "install"])


def test_the_admin_page_shows_it():
    rdma = {"perftest_installed": False,
            "install_problem": "Run on this server: sudo dpkg --configure -a"}
    assert ("warn", rdma["install_problem"]) in list(
        admin_status._rdma_problems(rdma))
    assert not list(admin_status._rdma_problems({"perftest_installed": False}))


def test_the_server_passes_it_on(monkeypatch):
    import run_tgen_server as server
    monkeypatch.setattr(system_deps, "last_problem", "half")
    monkeypatch.setattr(system_deps, "half_installed", True)
    with patch.object(server.admin_status, "can_do_rdma", return_value=False), \
         patch.object(server.os, "listdir", return_value=[]):
        assert server._rdma_state()["install_problem"] == "half"
        # A server without an RDMA card is not told about a missing tool.
        monkeypatch.setattr(system_deps, "half_installed", False)
        assert server._rdma_state()["install_problem"] == ""


@pytest.mark.parametrize("there, said", [(None, "no mirror"), ("/usr/bin/x", "")])
def test_a_problem_is_over_when_the_tools_are_there(monkeypatch, there, said):
    """Someone installed them by hand meanwhile."""
    import shutil
    import run_tgen_server as server
    monkeypatch.setattr(system_deps, "last_problem", "no mirror")
    monkeypatch.setattr(system_deps, "half_installed", False)
    monkeypatch.setattr(server.admin_status, "can_do_rdma", lambda *a: True)
    monkeypatch.setattr(shutil, "which", lambda *a, **k: there)
    assert server._rdma_state()["install_problem"] == said


# ---- opensm

_BLOCKS = re.compile(
    r"^opensm_was_there=0\n.*?^fi$|^if \[\[ \"\$opensm_was_there\".*?^fi$",
    re.S | re.M)


def _opensm_after_install(tmp_path, *, before):
    """Runs the two opensm parts of install_rdma.sh with a systemctl of our
    own. The packages bring opensm, turned on, in between."""
    script = (ROOT / "resources/dpdk/install_rdma.sh").read_text()
    first, second = (m.group(0) for m in _BLOCKS.finditer(script))
    calls = tmp_path / "calls"
    calls.write_text("")
    code = f"""
set -e
log_info() {{ echo "$*"; }}
there={int(before)}
systemctl() {{
    case "$1" in
        list-unit-files) [ $there = 1 ] && echo "opensm.service enabled enabled"; true ;;
        is-enabled) echo enabled ;;
        *) echo "$*" >> {calls} ;;
    esac
}}
command() {{ [ $there = 1 ]; }}
{first}
there=1
{second}
"""
    said = subprocess.run(["bash", "-c", code], capture_output=True, text=True,
                          timeout=20)
    assert said.returncode == 0, said.stderr
    return calls.read_text(), said.stdout


def test_an_opensm_from_before_is_not_touched(tmp_path):
    calls, said = _opensm_after_install(tmp_path, before=True)
    assert calls == ""
    assert "left as it is" in said


def test_an_opensm_that_the_install_brings_is_turned_off(tmp_path):
    calls, _ = _opensm_after_install(tmp_path, before=False)
    assert "disable --now opensm.service" in calls


def test_numactl_comes_with_the_tools():
    script = (ROOT / "resources/dpdk/install_rdma.sh").read_text()
    extra = re.search(r'^extra_packages="(.*?)"', script, re.M).group(1)
    assert "numactl" in extra.split()
