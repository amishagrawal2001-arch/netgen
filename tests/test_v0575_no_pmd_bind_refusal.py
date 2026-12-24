"""v0.5.75 — refuse bind when kernel driver has no DPDK PMD.

Operator-bite on srv06 (Jun 9 2026):

  "trying to bind dpdk on ens10f3 from admin console, screen seems
   to be hanging and does not enable DPDK."

ens10f3 is a BCM5719 — `tg3` chip. The DPDK bnxt PMD only
supports the modern NetXtreme-E/Thor controllers, NOT the
tg3 family (BCM5717/5719/5720). Clicking Bind triggered a
30s dpdk_bind.sh subprocess that succeeded at the sysfs level
(card moves to vfio-pci) but DPDK applications can't use it
because no PMD recognises the device.

Combined with two UI gaps that made it look like a hang:

  1. The button stayed clickable for tg3 cards — v0.5.47 only
     added a tooltip warning, not a disabled state.

  2. `bindInterface` had NO try/catch around the fetch, so
     a transient network error during the 30s subprocess
     produced silent failure (button re-enabled by .finally
     with no toast). The screen appeared to "hang then
     reset" without any explanation.

v0.5.75 ships:

  * Server `/api/dpdk/bind`: refuse with HTTP 409 + code
    `NO_PMD` when the current kernel driver is in the
    no-PMD set (tg3, e1000, e1000e, e100, r8169, atlantic).
    Reads the driver via sysfs symlink. `force=true`
    overrides (operator may have an out-of-tree PMD).

  * JS: render the Bind button DISABLED with label
    "Bind (no PMD)" for tg3-class drivers — not just
    tooltipped. The hint still shows on hover.

  * JS: `bindInterface` fetch wrapped in try/catch. Network
    errors get a toast explaining the bind may have
    disconnected the management NIC. Immediate "Binding
    <iface>…" toast on click so the operator sees the
    action started.

  * JS: NO_PMD 409 surfaces a tailored confirm dialog with
    the rejection reason and a Force/Cancel choice — before
    the generic active-routes check.
"""
from __future__ import annotations

import re
from pathlib import Path

from tests._admin_page import card, run_page

_BIND = """
    await t.click('button[data-act="bind"]'); await t.click('#ask-ok');
"""


_REPO = Path(__file__).resolve().parents[1]
_SERVER = _REPO / "run_tgen_server.py"


def _src() -> str:
    return _SERVER.read_text()


# ───────── Server-side NO_PMD guard ─────────


def test_dpdk_bind_refuses_no_pmd_drivers():
    src = _src()
    # v0.5.80 hoisted _NO_PMD_DRIVERS to module scope. The bind
    # function still references it for the 409 guard; the set
    # itself lives outside the function now.
    m = re.search(
        r"def dpdk_bind\(\)[\s\S]+?(?=\n@app\.route|\ndef [a-z_])",
        src,
    )
    assert m
    body = m.group(0)
    assert "_NO_PMD_DRIVERS" in body, (
        "dpdk_bind doesn't reference the no-PMD driver set"
    )
    # And the module-scope definition must exist and include the
    # canonical no-PMD drivers.
    for drv in ("tg3", "e1000", "e1000e", "r8169"):
        assert f'"{drv}"' in src, (
            f"_NO_PMD_DRIVERS missing {drv}"
        )


def test_dpdk_bind_reads_driver_from_sysfs():
    """The driver lookup must read the sysfs symlink (no
    subprocess), because dpdk_bind() runs in the request
    handler — a subprocess per request would add ~50ms."""
    src = _src()
    m = re.search(
        r"def dpdk_bind\(\)[\s\S]+?(?=\n@app\.route|\ndef [a-z_])",
        src,
    )
    body = m.group(0)
    assert "_get_driver_from_pci(pci)" in body
    lookup = re.search(
        r"def _get_driver_from_pci\(pci\)[\s\S]+?(?=\ndef )", src).group(0)
    assert "os.readlink" in lookup and "/driver" in lookup, (
        "dpdk_bind doesn't read driver from sysfs symlink"
    )
    assert "subprocess" not in lookup


def test_dpdk_bind_no_pmd_returns_409_with_code():
    """The refusal must use HTTP 409 + code='NO_PMD' so the
    front-end can offer a force=true override (same pattern as
    v0.2.76 BIND_UNSAFE)."""
    src = _src()
    m = re.search(
        r"def dpdk_bind\(\)[\s\S]+?(?=\n@app\.route|\ndef [a-z_])",
        src,
    )
    body = m.group(0)
    assert '"code": "NO_PMD"' in body
    assert "409" in body
    # And the operator gets the force=true escape hatch.
    assert '"can_force": True' in body


def test_dpdk_bind_force_true_bypasses_no_pmd_guard():
    """`force=true` skips the NO_PMD check — the operator may
    know about an out-of-tree PMD we don't ship."""
    src = _src()
    m = re.search(
        r"def dpdk_bind\(\)[\s\S]+?(?=\n@app\.route|\ndef [a-z_])",
        src,
    )
    body = m.group(0)
    # The NO_PMD block must be gated on `not force`.
    assert re.search(
        r"if\s+not\s+force\s+and\s+interface:\s*\n[\s\S]{0,800}?_NO_PMD_DRIVERS",
        body,
    ), "NO_PMD guard isn't gated on `not force`"


# ───────── Client-side renderer ─────────


def test_client_no_pmd_set_matches_server():
    """The page hides Bind for the same drivers the server refuses."""
    src = _src()
    start = src.index("_NO_PMD_DRIVERS = {")
    server = re.findall(r'^    "(\w+)"', src[start:src.index("}", start)], re.M)
    assert "tg3" in server
    assert sorted(run_page("return [...NO_DPDK_DRIVER]")) == sorted(server)


def test_client_renders_no_bind_button_for_no_pmd():
    """By driver name, and also when the server says it itself."""
    for row in (card(driver="tg3"), card(pmd_supported=False)):
        out = run_page("""
            return [t.all('button[data-act="bind"]').length, t.text('#iface-table-wrap tbody tr')];
        """, cards=[row])
        assert out[0] == 0
        assert "Cannot be used with DPDK." in out[1]


# ───────── Client-side fetch hardening ─────────


def test_bind_interface_tells_a_lost_connection():
    """A network error is shown, and does not look like a silent hang."""
    out = run_page(_BIND + "return t.toasts().join(' ');", cards=[card()],
                   extra={"POST /api/dpdk/bind": "down"})
    assert "The server does not answer." in out


def test_bind_interface_immediate_progress_toast():
    """A bind takes 5 to 30 s, so the page says at once that it runs."""
    out = run_page(_BIND + "return t.toasts()[0];", cards=[card()],
                   extra={"POST /api/dpdk/bind": {"json": {"success": True}}})
    assert out.startswith("Binding ens2f0.")


def test_bind_interface_handles_no_pmd_409():
    """The server says no because DPDK has no driver: the page asks, and
    only then sends force."""
    refusal = {"status": 409, "json": {
        "success": False, "code": "NO_PMD", "can_force": True,
        "error": "DPDK does not support tg3. Use force=true to override."}}
    out = run_page(_BIND + """
        const q = t.question(), sent = t.posts('/api/dpdk/bind').length;
        await t.click('#ask-ok');
        return {q, sent, last: t.posts('/api/dpdk/bind').pop().body.force};
    """, cards=[card()], extra={"POST /api/dpdk/bind": [
        refusal, {"json": {"success": True}}]})
    assert out["q"].startswith("DPDK cannot use this card")
    assert "force=true" not in out["q"]
    assert out["sent"] == 1 and out["last"] is True


# ───────── Version ─────────


def test_pyproject_version_at_least_0575():
    pyproject = (_REPO / "pyproject.toml").read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 75), (
        f"Version {m.group(1)} < 0.5.75"
    )
