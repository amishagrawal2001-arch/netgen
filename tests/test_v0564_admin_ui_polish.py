"""v0.5.64 — admin UI hugepages tri-state pill + detailed error
toast + per-button busy guard.

Audit findings M13 + M14 + M15.

M13: `$('p-hugepages').style.color = (d.hugepages.total === 0)
? 'var(--bad)' : 'var(--ink)'`. Pre-fix only red vs default.
When all pages are EXHAUSTED (free === 0 with total > 0,
classic sign of a leaked DPDK process or competing app), the
operator saw `1024 / 0` in normal black text and missed it.
Now: red (total=0) / orange (free=0) / ink (otherwise).

M14: failure toast: `'Failed: ' + (d.message || d.error ||
'unknown')`. Many endpoints surface their real error under
`output` or `stderr` (dpdk_bind.sh stderr, modprobe stderr).
Toast lost the actual reason. Fall through to `output` and
`stderr` before defaulting.

M15: `btn-load-modules` / `btn-config-iommu` / `btn-config-hp`
had no disable while in-flight — triple-click → three
concurrent installs. Wrap each handler in `withButtonBusy` that
disables on entry and re-enables in finally.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests._admin_page import card, health, run_page

_NO_VFIO = {"vfio": {"vfio_loaded": False, "vfio_pci_loaded": False},
            "iommu": {"enabled": False}}


def test_hugepages_pill_is_tri_state():
    """No pages, all pages taken and pages free look different. "All in
    use" is what a leaked DPDK process looks like."""
    def shown(**pages):
        return run_page("""
            const v = t.$('#p-hugepages'), c = v.children[0];
            return [v.textContent, c ? c.className : ''];
        """, health_answer=health(hugepages=pages))
    assert shown(total=0, free=0, per_size={"2MB": 0, "1GB": 0}) == \
        ["None", "t-warn"]
    assert shown(total=1024, free=0) == \
        ["all in use of 1,024 pages (2 GB)", "t-warn"]
    assert shown(total=1024, free=1000) == \
        ["1,000 free of 1,024 pages (2 GB)", ""]


def test_toast_fail_helper_includes_output_and_stderr():
    """Some endpoints put the real reason in `output` or `stderr`; it must
    reach the operator."""
    for field in ("message", "error", "output", "stderr"):
        out = run_page("""
            await t.click('#btn-load-modules'); return t.toasts();
        """, health_answer=health(**_NO_VFIO), cards=[card()], extra={
            "POST /api/dpdk/load_modules": {
                "status": 500, "json": {"success": False,
                                        field: "modprobe says no"}}})
        assert "modprobe says no" in out[0], field


def test_button_comes_back_after_an_error():
    """An answer that never comes, or is not JSON, must not leave the
    button off."""
    for answer in ("down", {"status": 500, "text": "<h1>Error</h1>"}):
        out = run_page("""
            await t.click('#btn-load-modules');
            return [t.$('#btn-load-modules').disabled, t.toasts().length];
        """, health_answer=health(**_NO_VFIO), cards=[card()], extra={
            "POST /api/dpdk/load_modules": answer})
        assert out == [False, 1]


@pytest.mark.parametrize("button, path, asks", [
    ("btn-load-modules", "/api/dpdk/load_modules", False),
    ("btn-config-iommu", "/api/dpdk/iommu", True),
    ("btn-config-hp", "/api/dpdk/hugepages", True),
])
def test_second_click_does_not_start_it_twice(button, path, asks):
    """The button is off while its request runs, so a triple click sends
    one request."""
    out = run_page("""
        const b = t.$('#%s');
        for (let i = 0; i < 3; i++) if (!b.disabled) b.click();
        await t.settle();
        if (%s) await t.click('#ask-ok');
        return t.posts('%s').length;
    """ % (button, "true" if asks else "false", path),
        health_answer=health(**_NO_VFIO), cards=[card()], extra={
            f"POST {path}": {"json": {"success": True}}})
    assert out == 1


def test_pyproject_version_at_least_0564():
    pyproject = (
        Path(__file__).resolve().parents[1] / "pyproject.toml"
    ).read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 64), (
        f"Version {m.group(1)} < 0.5.64"
    )
