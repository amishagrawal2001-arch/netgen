"""v0.5.78 — service status card, disk-space, connection-lost
banner, driver allowlist, PCI class tightening, hugepages JS
bounds.

Continues the audit drive. Covers:
  - HIGH #4: netgen-server service status card
  - MEDIUM #6: connection-lost banner (sticky if >90s)
  - MEDIUM #9: disk-space visibility for /tmp, /var/lib/netgen,
    /opt/netgen-server with warn <1 GB / critical <100 MB
  - HIGH #3: driver-name allowlist regex `^[A-Za-z0-9_-]{1,32}$`
    before label-string interpolation in JS
  - LOW endpoint #8: tighten iface-table PCI class filter from
    `startswith("02")` to `_cls[:4] in ("0200", "0207")` (drops
    rare class 0280 "other network controller")
  - LOW #15: hugepages JS bounds — typed values like 100000 used
    to silently pass to server
"""
from __future__ import annotations

import re
from pathlib import Path

from tests._admin_page import card, health, run_page


_REPO = Path(__file__).resolve().parents[1]
_SERVER = _REPO / "run_tgen_server.py"


def _src() -> str:
    return _SERVER.read_text()


def _health_body() -> str:
    src = _src()
    m = re.search(      # with its slow parts, which stand before it
        r"def _dpdk_libraries\(\)[\s\S]+?return\s+jsonify\(out\)",
        src,
    )
    return m.group(0)


# ─── Service status (HIGH #4) ───


def test_health_includes_service_block():
    body = _health_body()
    for k in ("active", "since_iso", "pid", "uptime_sec", "mem_mb"):
        assert f'"{k}"' in body, f"service block missing {k}"
    assert 'out["service"] = service' in body


def test_health_calls_systemctl_show():
    body = _health_body()
    assert "systemctl" in body and "ActiveState" in body, (
        "service status doesn't call systemctl show with ActiveState"
    )


def test_health_reads_uptime_from_proc_stat():
    """Uptime should be computed from /proc/<pid>/stat starttime,
    not from `systemctl status` text scraping (which is brittle
    across distros)."""
    body = _health_body()
    assert "/proc/uptime" in body
    assert "/proc/{service['pid']}/stat" in body or "/stat" in body


def test_admin_js_renders_service_card():
    out = run_page("return t.text('#card-server')", health_answer=health(
        service={"active": True, "uptime_sec": 3700, "pid": 42, "mem_mb": 90}))
    for text in ("Running", "1 h 1 min", "90 MB (process 42)"):
        assert text in out


# ─── Disk space (MEDIUM #9) ───


def test_health_includes_disk_block():
    body = _health_body()
    assert '"disk"' in body or 'out["disk"] = disk' in body
    # All three watched paths.
    assert "/tmp" in body
    assert "/var/lib/netgen" in body
    assert "/opt/netgen-server" in body
    # Uses shutil.disk_usage.
    assert "disk_usage" in body


def test_health_disk_warns_at_low_threshold():
    body = _health_body()
    assert "1024" in body, "No 1 GB warn threshold for disk space"
    assert "Disk low" in body or "Disk critical" in body


def test_admin_js_renders_disks_with_color_thresholds():
    """Under 15 % free is a warning, under 10 % or 1 GB a fault. The page
    judges the same way when the server gives no level."""
    for free, total, color in ((20000, 100000, None), (14000, 100000, "t-warn"),
                               (9000, 100000, "t-bad"), (900, 2000, "t-bad")):
        out = run_page("""
            const e = t.$('#disk-rows .t-warn, #disk-rows .t-bad'); return e.className;
        """ if color else "return t.all('#disk-rows .t-warn, #disk-rows .t-bad').length",
            health_answer=health(disks=[{
                "name": "Main disk", "path": "/", "free_mb": free,
                "total_mb": total}]))
        assert out == (color or 0), (free, total)


# ─── Connection-lost banner (MEDIUM #6) ───


def test_admin_js_connection_lost_banner():
    """After the first missed answer the page says that its values may be
    old, and how old, tries again soon, and stops saying it when the server
    is back."""
    out = run_page("""
        const r = 'GET /api/admin/health', good = t.routes[r], b = t.$('#banner-conn-lost');
        const seen = [b.hidden]; t.routes[r] = 'down';
        await t.advance(40000); seen.push(b.hidden, t.text('#banner-conn-lost'));
        t.routes[r] = good; await t.advance(5000); seen.push(b.hidden);
        return seen;
    """)
    assert out[:2] == [True, False] and out[3] is True
    assert re.search(r"The server does not answer\. Last answer (3\d|40) s ago\. "
                     r"The values below may be old\.", out[2]), out[2]


def test_admin_js_stamps_last_health_ok_on_success():
    src = _src()
    # The success path of refreshHealth must update the stamp.
    idx = src.find("async function refreshHealth(")
    body = src[idx:idx + 3000]
    assert "_lastHealthOkMs = Date.now()" in body, (
        "refreshHealth doesn't stamp _lastHealthOkMs on success"
    )


# ─── Driver-name allowlist (HIGH #3) ───


def test_js_driver_name_allowlist_regex():
    """The server loads the driver it is given, and the saved name comes
    from a POST anyone can send: only a plain name is passed on."""
    for saved, sent in (("bnxt_en", "bnxt_en"), ("x; reboot", "")):
        out = run_page("""
            await t.click('button[data-act="unbind"]'); await t.click('#ask-ok');
            return t.posts('/api/dpdk/unbind')[0].body.kernel_driver;
        """, cards=[card(name="N/A", driver="vfio-pci", status="dpdk-bound")],
            extra={"POST /api/dpdk/unbind": {"json": {"success": True}},
                   "GET /api/admin/bind_history": {"json": {"history": {
                       "0000:3b:00.0": {"name": "ens2f0",
                                        "kernel_driver": saved}}}}})
        assert out == sent


# ─── PCI class filter tightening (LOW endpoint #8) ───


def test_iface_filter_whitelists_0200_and_0207():
    src = _src()
    # Find the iface append site context.
    idx = src.find('"card_model": _detect_nic_model(pci)')
    pre = src[max(0, idx - 3500):idx]
    # The new tighter check.
    assert re.search(
        r'_cls\[:4\]\s+in\s+\("0200",\s*"0207"\)',
        pre,
    ), (
        "iface filter not tightened to {0200, 0207} — class 0280 "
        "still leaks through"
    )


# ─── Hugepages JS bounds (LOW #15) ───


def test_hugepages_js_enforces_upper_bound():
    """65536 pages are 128 GB; more would starve the server."""
    for pages, asked in ((65537, False), (63, False), (65536, True)):
        out = run_page("""
            await t.type('#hp-pages', '%d'); await t.click('#btn-config-hp');
            return [t.question() !== '', t.toasts().join()];
        """ % pages)
        assert out[0] is asked, pages
        assert asked or "from 64 to 65536" in out[1]


# ─── Version ───


def test_pyproject_version_at_least_0578():
    pyproject = (_REPO / "pyproject.toml").read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 78)
