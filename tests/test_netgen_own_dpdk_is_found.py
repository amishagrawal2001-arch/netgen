"""netgen's own DPDK on a server that also has the DPDK of another team.

install_dpdk.sh leaves theirs in /usr/local as it is and puts netgen's into
/opt/netgen-dpdk. pkg-config doesn't look there by itself: the server would
report their version and warn about it, and netgen-upgrade would build the
sender with theirs. pkg-config is a small stand-in here.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

# Before run_tgen_server opens its database at import.
os.environ.setdefault("NETGEN_DB_PATH", os.path.join(tempfile.mkdtemp(prefix="ng_own_dpdk_"), "t.db"))

from utils import dpdk_tx_worker    # noqa: E402

REPO = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="needs a shell")


@pytest.fixture
def two_dpdks(tmp_path, monkeypatch):
    """Theirs is what pkg-config finds by itself. Returns the folder of ours."""
    for name, version in (("theirs", "20.11.3"), ("ours", "23.11.0")):
        (tmp_path / name / "lib/pkgconfig").mkdir(parents=True)
        (tmp_path / name / "lib/pkgconfig/libdpdk.pc").write_text(version + "\n")
    tool = tmp_path / "bin/pkg-config"
    tool.parent.mkdir()
    tool.write_text(f"""#!/bin/sh
for dir in $(echo "$PKG_CONFIG_PATH" | tr ':' ' ') {tmp_path}/theirs/lib/pkgconfig; do
  [ -f "$dir/libdpdk.pc" ] || continue
  case "$1" in --modversion) cat "$dir/libdpdk.pc";; --variable=libdir) dirname "$dir";; esac
  exit 0
done
exit 1
""")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tool.parent}:{os.environ['PATH']}")
    monkeypatch.delenv("PKG_CONFIG_PATH", raising=False)
    ours = tmp_path / "ours/lib/pkgconfig"
    monkeypatch.setattr(dpdk_tx_worker, "OWN_DPDK_PC_DIR", str(ours), raising=False)
    return ours


def test_the_server_reports_the_dpdk_that_netgen_uses(two_dpdks):
    import run_tgen_server as srv
    client = srv.app.test_client()
    status = client.get("/api/dpdk/status").get_json()
    assert status["dpdk_installed"] is True and status["dpdk_version"] == "23.11.0"
    health = client.get("/api/admin/health").get_json()
    assert health["dpdk"]["version"] == "23.11.0"
    assert health["dpdk"]["version_mismatch"] is False
    assert not [i for i in health["issues"] if "target 23.11" in i]


def test_the_only_dpdk_of_the_server_is_still_found(two_dpdks):
    (two_dpdks / "libdpdk.pc").unlink()
    import run_tgen_server as srv
    status = srv.app.test_client().get("/api/dpdk/status").get_json()
    assert status["dpdk_installed"] is True and status["dpdk_version"] == "20.11.3"


def test_the_sender_gets_the_libraries_of_ours(two_dpdks):
    path = dpdk_tx_worker.resolve_dpdk_ld_library_path("")
    assert str(two_dpdks.parent) in path.split(":")


def test_netgen_upgrade_builds_the_sender_with_ours(two_dpdks, tmp_path, monkeypatch):
    loader = importlib.machinery.SourceFileLoader("ngu_own", str(REPO / "scripts/tarball/netgen-upgrade"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("ngu_own", loader))
    loader.exec_module(mod)
    assert mod._dpdk_build_env()["PKG_CONFIG_PATH"].startswith("/opt/netgen-dpdk/lib/")
    source = tmp_path / "dpdk"
    for worker in ("tx_worker", "rx_worker"):
        (source / worker).mkdir(parents=True)
        for name in (f"{worker}.c", "meson.build"):
            (source / worker / name).write_text("")
    python = tmp_path / "bin/python"
    python.write_text(f"#!/bin/sh\necho {source}\n")
    # Notes the DPDK of every build, and what the linker is told.
    for tool, body in (("meson", f'echo "$LDFLAGS" >> {tmp_path}/flags; mkdir -p "$3"'), ("ninja", ":")):
        (tmp_path / "bin" / tool).write_text(f"#!/bin/sh\n[ $1 = setup ] || exit 1\n{body}\n")
        (tmp_path / "bin" / tool).chmod(0o755)
    python.chmod(0o755)
    monkeypatch.setenv("PKG_CONFIG_PATH", str(two_dpdks))
    mod._rebuild_tx_worker(tmp_path, python)
    mod._rebuild_rx_worker(tmp_path, python)
    flags = (tmp_path / "flags").read_text().split()
    assert flags == [f"-Wl,--disable-new-dtags,-rpath,{two_dpdks.parent}"] * 2


def test_both_copies_of_netgen_upgrade_are_the_same():
    assert (REPO / "scripts/tarball/netgen-upgrade").read_bytes() == \
        (REPO / "resources/tarball/netgen-upgrade").read_bytes()


def test_the_report_script_looks_there_too(two_dpdks, tmp_path):
    text = (REPO / "resources/dpdk/verify_dpdk.sh").read_text(encoding="utf-8")
    start = text[:text.index("# 2. Check DPDK tools")]
    script = tmp_path / "verify.sh"
    script.write_text(start.replace("/opt/netgen-dpdk/lib/$(uname -m)-linux-gnu/pkgconfig", str(two_dpdks)))
    out = subprocess.run(["/bin/bash", str(script)], capture_output=True, text=True).stdout
    assert "version 23.11.0" in out
