"""v0.5.72 — admin UI polish + /api/admin/health worker-stall fix.

Audit findings M6, M8, M11, plus LOW items.

M6: _module_loaded ran subprocs (lsmod + modinfo) on every
admin/health call. 4 subprocs × up to 5s = 20s worst-case stall
on a contended box. Memoize for 10s. Also align the builtin
detection with /api/dpdk/verify's two-clause check.

M8: per-row Bind/Unbind handlers in the iface table used the
bare `Bind failed: ${data.message || ...}` toast — losing stderr
and output. Replace with toastFailDetailed (v0.5.64 helper).

M11: btn-refresh wasn't wrapped in withButtonBusy. Triple-clicks
on the Refresh button fired concurrent fetches that the in-flight
guard swallowed silently — but the button gave no feedback.

LOW: document.title is now `Netgen admin — <hostname>`; the
danger Configure IOMMU button gets a ⚠ glyph + aria-label.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from tests._admin_page import card, health, run_page


_SERVER = Path(__file__).resolve().parents[1] / "run_tgen_server.py"


def _src() -> str:
    return _SERVER.read_text()


def test_kernel_modules_are_read_without_a_program(monkeypatch, tmp_path):
    """Clients ask for the health all the time. modinfo and lsmod for each
    module used to hold the answer up; the kernel's own files say the same.
    A module that is built in is never in the list of loaded ones."""
    from utils import admin_status
    release = tmp_path / "lib" / os.uname().release
    release.mkdir(parents=True)
    (release / "modules.builtin").write_text(
        "kernel/drivers/vfio/vfio.ko\nkernel/drivers/vfio/pci/vfio-pci.ko\n")
    loaded = tmp_path / "modules"
    loaded.write_text("ib_uverbs 163840 2 rdma_ucm,mlx5_ib, Live 0x0\n"
                      "vfio_pci_core 90112 1 pds_vfio_pci, Live 0x0\n")
    monkeypatch.setattr(admin_status, "LIB_MODULES", str(tmp_path / "lib"))
    monkeypatch.setattr(admin_status, "PROC_MODULES", str(loaded))
    monkeypatch.setattr(admin_status.subprocess, "run", None)
    names = ("vfio", "vfio-pci", "ib_uverbs", "rdma_ucm")
    assert admin_status.loaded_modules(names) == {
        "vfio": True, "vfio-pci": True, "ib_uverbs": True, "rdma_ucm": False}
    (release / "modules.builtin").unlink()
    assert not any(admin_status.loaded_modules(("vfio", "vfio-pci")).values())


def test_per_row_bind_shows_the_real_reason():
    """The output of the failed bind reaches the operator."""
    out = run_page("""
        await t.click('button[data-act="bind"]'); await t.click('#ask-ok');
        return t.toasts().join(' ');
    """, cards=[card()], extra={"POST /api/dpdk/bind": {
        "status": 500, "json": {"success": False, "stderr": "no IOMMU"}}})
    assert "no IOMMU" in out


def test_per_row_unbind_shows_the_real_reason():
    out = run_page("""
        await t.click('button[data-act="unbind"]'); await t.click('#ask-ok');
        return t.toasts().join(' ');
    """, cards=[card(name="N/A", driver="vfio-pci", status="dpdk-bound")],
        extra={"POST /api/dpdk/unbind": {
            "status": 500, "json": {"success": False, "output": "busy"}}})
    assert "busy" in out


def test_btn_refresh_reads_once_per_click():
    """The button is off while it reads, so a triple click reads once."""
    out = run_page("""
        const n = () => t.calls.filter(c => c.path === '/api/dpdk/interfaces').length;
        const before = n(), b = t.$('#btn-refresh');
        b.click(); const off = b.disabled; b.click(); b.click();
        await t.settle(); return [off, n() - before, b.disabled];
    """)
    assert out == [True, 1, False]


def test_document_title_includes_hostname():
    """People keep one tab per server open."""
    assert run_page("return document.title",
                    health_answer=health(hostname="srv-7")) == "netgen: srv-7"


def test_iommu_button_says_that_it_needs_a_reboot():
    """The button changes the start settings and never reboots by itself;
    its label and the question say so."""
    out = run_page("""
        const label = t.text('#btn-config-iommu');
        await t.click('#btn-config-iommu'); const q = t.question();
        await t.click('#ask-ok');
        return {label, q, body: t.posts('/api/dpdk/iommu')[0].body};
    """, cards=[card()], health_answer=health(iommu={"enabled": False}),
        extra={"POST /api/dpdk/iommu": {"json": {"success": True}}})
    assert "needs a reboot later" in out["label"]
    assert "this button does not reboot" in out["q"]
    assert out["body"] == {"enable": True, "reboot": False,
                           "cpu_vendor": "intel"}


def test_pyproject_version_at_least_0572():
    pyproject = (
        Path(__file__).resolve().parents[1] / "pyproject.toml"
    ).read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 72), (
        f"Version {m.group(1)} < 0.5.72"
    )
