"""v0.5.91 — Diagnostics + ID batch.

Three new operator-facing features in the iface table:

1. **Driver / firmware version** — `ethtool -i` parsed once
   per iface (60s TTL) and surfaced as an inline `· fw <ver>`
   badge in the kernel-driver column. Hovering the badge
   shows full driver/version/firmware in a tooltip.

2. **Flash LED** (💡) — new per-row button. POSTs to
   `/api/admin/iface/<name>/flash` which spawns `ethtool -p
   <name> 5`. Operator can spot which physical cable belongs
   to which kernel iface name. Admin-gated.

3. **Click-row-to-expand drawer** (ℹ️) — fetches
   `/api/admin/iface/<name>/details` which collects link
   settings, drvinfo, feature flags, coalescing, ring,
   stats, and permanent address via separate `ethtool`
   commands. Rendered as a sibling row below the clicked
   one with one collapsible `<details>` block per section.
"""
from __future__ import annotations

import re
from pathlib import Path

from tests._admin_page import card, run_page


_REPO = Path(__file__).resolve().parents[1]
_SERVER = _REPO / "run_tgen_server.py"


def _src() -> str:
    return _SERVER.read_text()


# ─── _ethtool_drvinfo helper ───


def test_drvinfo_helper_defined():
    src = _src()
    assert "def _ethtool_drvinfo(" in src
    assert "_DRVINFO_CACHE" in src
    assert "_DRVINFO_CACHE_TTL" in src


def test_drvinfo_helper_parses_canonical_fields():
    src = _src()
    m = re.search(
        r"def _ethtool_drvinfo[\s\S]+?(?=\ndef _)",
        src,
    )
    assert m
    body = m.group(0)
    # Maps ethtool -i field names → canonical keys.
    assert '"driver"' in body
    assert '"firmware-version"' in body
    assert '"fw_version"' in body
    assert '"bus-info"' in body
    assert '"expansion-rom-version"' in body
    # 2-second subprocess timeout.
    assert "timeout=2" in body


def test_drvinfo_cache_ttl_60s():
    src = _src()
    m = re.search(r"_DRVINFO_CACHE_TTL\s*=\s*([0-9.]+)", src)
    assert m and float(m.group(1)) >= 30.0, (
        "TTL too low for static driver-info"
    )


def test_drvinfo_validates_iface_name_before_subprocess():
    src = _src()
    m = re.search(
        r"def _ethtool_drvinfo[\s\S]+?(?=\ndef _)",
        src,
    )
    body = m.group(0)
    assert "_RE_IFACE_NAME" in body, (
        "drvinfo helper doesn't validate iface name — could pass "
        "operator-supplied junk to subprocess"
    )


# ─── _ethtool_full_dump helper ───


def test_full_dump_helper_defined():
    src = _src()
    assert "def _ethtool_full_dump(" in src


def test_full_dump_covers_all_standard_sections():
    src = _src()
    m = re.search(
        r"def _ethtool_full_dump[\s\S]+?(?=\ndef _)",
        src,
    )
    assert m
    body = m.group(0)
    # Required ethtool views — operator's go-to debug set.
    for label in ("link", "drvinfo", "features", "coalesce",
                  "ring", "stats", "perm_addr"):
        assert f'"{label}"' in body, f"Missing section: {label}"
    # Each section has a 3s timeout.
    assert "timeout=3" in body


# ─── Iface response surface ───


def test_iface_response_includes_drvinfo():
    """The /api/dpdk/interfaces response must include `drvinfo`
    per row so the JS can render the firmware badge."""
    src = _src()
    assert '"drvinfo": _ethtool_drvinfo(iface)' in src


# ─── New endpoints ───


def test_flash_endpoint_defined():
    src = _src()
    assert '@app.route("/api/admin/iface/<iface>/flash"' in src
    assert "def api_admin_iface_flash(" in src


def test_flash_endpoint_admin_gated():
    src = _src()
    m = re.search(
        r'@app\.route\("/api/admin/iface/<iface>/flash"[\s\S]'
        r'{0,300}?def api_admin_iface_flash',
        src,
    )
    assert m and "@require_role" in m.group(0)


def test_flash_endpoint_uses_ethtool_p():
    src = _src()
    m = re.search(
        r"def api_admin_iface_flash[\s\S]+?(?=\n@app\.route|\ndef )",
        src,
    )
    body = m.group(0)
    assert '"ethtool"' in body and '"-p"' in body
    # Uses Popen so the API returns immediately rather than
    # blocking for the full 5-second blink.
    assert "subprocess.Popen" in body


def test_flash_endpoint_clamps_seconds_1_to_60():
    src = _src()
    m = re.search(
        r"def api_admin_iface_flash[\s\S]+?(?=\n@app\.route|\ndef )",
        src,
    )
    body = m.group(0)
    # Operator-supplied `seconds` must be bounded.
    assert "max(1, min(60" in body


def test_details_endpoint_defined():
    src = _src()
    assert '@app.route("/api/admin/iface/<iface>/details"' in src
    assert "def api_admin_iface_details(" in src


def test_details_endpoint_returns_drvinfo_and_sections():
    src = _src()
    m = re.search(
        r"def api_admin_iface_details[\s\S]+?(?=\n@app\.route|\ndef )",
        src,
    )
    body = m.group(0)
    # v0.5.96 (audit M2): the handler now delegates through
    # `_iface_details_cached(iface)` which calls
    # `_ethtool_drvinfo` + `_ethtool_full_dump` internally and
    # bounds the cost behind a 10s TTL. Verify the response
    # still surfaces both keys (the response builder unpacks
    # the cached payload).
    assert "_iface_details_cached(iface)" in body or (
        '_ethtool_drvinfo(iface)' in body
        and '_ethtool_full_dump(iface)' in body
    )
    assert '"drvinfo"' in body
    assert '"sections"' in body


# ─── JS surface ───


def test_iface_row_renders_flash_and_details_buttons():
    out = run_page("return t.all('button[data-act]').map(b => b.dataset.act)",
                   cards=[card()])
    assert {"flash", "details", "up", "down", "reset"} <= set(out)


def test_firmware_is_shown_next_to_the_driver():
    out = run_page("return t.text('td[data-label=\"State\"]')",
                   cards=[card(drvinfo={"fw_version": "28.43"})])
    assert "Driver bnxt_en, firmware 28.43" in out


def test_details_show_link_driver_and_counters():
    """Opens on the first click, closes on the second, and does not ask the
    server again right away."""
    out = run_page("""
        const b = t.$('button[data-act="details"]'); await t.click(b);
        const text = t.text('.details-row'); await t.click(b);
        const rows = t.all('.details-row').length; await t.click(b);
        return {text, rows, asked: t.calls.filter(c => c.path.endsWith('/details')).length};
    """, cards=[card()], extra={
        "GET /api/admin/iface/ens2f0/details": {"json": {"sections": {
            "link": {"stdout": "Speed: 100G"}, "drvinfo": {"stdout": "bnxt"},
            "stats": {"stdout": "rx: 1"}}}}})
    for text in ("Link settings", "Speed: 100G", "Driver", "Driver counters"):
        assert text in out["text"]
    assert out["rows"] == 0 and out["asked"] == 1


def test_flash_branch_handles_failure_with_toast():
    """Not every card has a light, and the page says when it fails."""
    path = "POST /api/admin/iface/ens2f0/flash"
    test = "await t.click('button[data-act=\"flash\"]'); return t.toasts().join();"
    assert "blinks for 5 seconds" in run_page(
        test, cards=[card()], extra={path: {"json": {"success": True}}})
    assert "not supported" in run_page(
        test, cards=[card()],
        extra={path: {"status": 500, "json": {"error": "not supported"}}})
    assert "does not answer" in run_page(
        test, cards=[card()], extra={path: "down"})


# ─── Version ───


def test_pyproject_version_at_least_0591():
    pyproject = (_REPO / "pyproject.toml").read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 91)
