"""v0.5.374 — 2 bug fixes + 2 admin console cards.

E1  DHCP restart async QThread + Cancel (main-thread freeze fix)
E2  Stream stats numeric sort (NumericSortItem)
E3  /admin Upgrade Wheel card (wires existing v0.5.23 endpoints)
E4  /admin Restart Server button + running-version drift indicator

DHCP-restart QThread refactor closes the last client-side UI-
freeze finding from the v0.5.372 audit. Admin console coverage
gaps for Cache Flush / Journal / Streams / FRR / Chassis remain
in the deferred queue for v0.5.375+.
"""
from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

from tests._admin_page import health, run_page

_WHEEL = "ostg_trafficgen-1.3.0-py3-none-any.whl"
_UPGRADE = """
    t.$('#upgrade-wheel-file').files = [{name: '%s', size: 30 * 1048576}];
    await t.click('#btn-upgrade-wheel');
""" % _WHEEL


def _upgrade(test, log, **answers):
    return run_page(_UPGRADE + test, extra={
        "POST /api/admin/upgrade_wheel": {"json": {"ok": True}},
        "GET /api/admin/upgrade_wheel/log": log}, **answers)

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))


def _read(rel: str) -> str:
    return (_REPO / rel).read_text()


# ─── AST sanity ───


def test_all_files_ast_parse():
    for _f in ("run_tgen_server.py",
               "utils/devices_tab_dhcp.py",
               "traffic_client/statistics_section.py"):
        ast.parse(_read(_f))


# ─── E1: DHCP restart async ───


def test_e1_marker_present():
    src = _read("utils/devices_tab_dhcp.py")
    assert "v0.5.374 (audit dhcp-restart-ui-freeze)" in src


def test_e1_worker_class_defined():
    """A QThread subclass must wrap the requests.post so the main
    thread doesn't freeze during the ≤60s server-side cycle."""
    src = _read("utils/devices_tab_dhcp.py")
    assert "class RestartDHCPWorker(QThread):" in src
    # Signals for both success + error branches.
    assert "finished_ok = pyqtSignal(object)" in src
    assert "finished_err = pyqtSignal(str)" in src


def test_e1_cancel_button_added():
    """The QProgressDialog Cancel arg must be a real "Cancel"
    string now (was None pre-fix)."""
    src = _read("utils/devices_tab_dhcp.py")
    # Look inside the specific block we changed. The pre-fix `None`
    # remains as an argument in other progress dialogs; here we
    # care about the DHCP-restart-worker one.
    m = re.search(
        r"v0\.5\.374 \(audit dhcp-restart-ui-freeze\)[\s\S]{0,3500}?_prog\.canceled\.connect",
        src,
    )
    assert m, "DHCP restart Cancel wiring not found"
    body = m.group(0)
    assert '"Cancel"' in body


def test_e1_worker_started_and_awaited():
    """The worker must be .start()ed and the modal dialog exec_()
    used to block on this window (not the whole app) until the
    worker finishes or the operator cancels."""
    src = _read("utils/devices_tab_dhcp.py")
    m = re.search(
        r"v0\.5\.374 \(audit dhcp-restart-ui-freeze\)[\s\S]{0,4500}?resp = _result_box",
        src,
    )
    assert m
    body = m.group(0)
    assert "_worker.start()" in body
    assert "_prog.exec_()" in body
    assert "_worker.finished_ok.connect" in body
    assert "_worker.finished_err.connect" in body
    # Anti-GC guard (matches the refresh path's pattern).
    assert "isFinished()" in body or "wait(" in body


# ─── E2: Stream stats numeric sort ───


def test_e2_marker_present():
    src = _read("traffic_client/statistics_section.py")
    assert "v0.5.374 (audit stream-stats-string-sort)" in src


def test_e2_numeric_sort_item_subclass_defined():
    src = _read("traffic_client/statistics_section.py")
    assert "class NumericSortItem(QTableWidgetItem):" in src
    # Custom __lt__ must exist so Qt sorts by the numeric backing.
    assert "def __lt__(self, other):" in src


def test_e2_helper_factory_defined():
    src = _read("traffic_client/statistics_section.py")
    assert "def _make_numeric_item(display, value):" in src
    # Attaches numeric via Qt.UserRole.
    assert "setData(Qt.UserRole" in src


def test_e2_all_6_numeric_columns_use_helper():
    """TX Count, RX Count, TX Rate, RX Rate, TX bps, RX bps —
    all six numeric cells in the stream stats row must build via
    _make_numeric_item (not the plain QTableWidgetItem(display)
    that was silently text-sorted)."""
    src = _read("traffic_client/statistics_section.py")
    # Section runs from "TX Count" comment through the RX Bit Rate
    # setItem — 6 helper calls inside that span.
    m = re.search(
        r"# TX Count[\s\S]+?self\.stream_statistics_table\.setItem\(row, 8",
        src,
    )
    assert m
    body = m.group(0)
    _count = body.count("_make_numeric_item(")
    assert _count == 6, (
        f"Expected 6 numeric cells wired through helper; got {_count}"
    )


# ─── E3: Upgrade Wheel card ───


def test_e3_card_shows_the_upgrade():
    """The card has a file box and a button, and shows how the upgrade goes."""
    out = _upgrade("""
        await t.click('#ask-ok');
        return {state: t.text('#upgrade-state'), log: t.$('#log').textContent};
    """, {"json": {"running": True, "started_at": "2026-12-24T10:00:00Z",
                   "log": "pip"}})
    assert out == {"state": "Upgrade is running. Started 24 Dec 10:00 UTC.",
                   "log": "pip"}


def test_e3_click_handler_uploads_multipart():
    """Asks first, then uploads the file in the form field `wheel`."""
    out = _upgrade("""
        const q = t.question(), before = t.posts('/api/admin/upgrade_wheel').length;
        await t.click('#ask-ok');
        return {q, before, body: t.posts('/api/admin/upgrade_wheel')[0].body};
    """, {"json": {"running": True}})
    assert out["q"].startswith("Upgrade netgen from 1.2.3 to 1.3.0?")
    assert out["before"] == 0
    assert out["body"]["wheel"]["name"] == _WHEEL


def test_e3_log_is_followed_until_the_upgrade_has_ended():
    """The page reads the upgrade log every 2 s and stops at the end."""
    out = _upgrade("""
        await t.click('#ask-ok');
        const n = () => t.calls.filter(c => c.path === '/api/admin/upgrade_wheel/log').length;
        const a = n(); await t.advance(4000); const b = n();
        t.routes['GET /api/admin/upgrade_wheel/log'] = {json: {running: false, return_code: 1, log: 'x'}};
        await t.advance(2000); const c = n(); await t.advance(10000);
        return [b - a, c - b, n() - c];
    """, {"json": {"running": True, "log": "pip"}})
    assert out == [2, 1, 0]


# ─── E4: Restart Server + running-version ───


def test_e4_marker_present():
    src = _read("run_tgen_server.py")
    assert "v0.5.374 (audit admin-server-card-restart-button)" in src


def test_e4_restart_button_in_html():
    src = _read("run_tgen_server.py")
    assert 'id="btn-restart-server"' in src


def test_e4_running_version_row_in_html():
    src = _read("run_tgen_server.py")
    assert 'id="p-svc-running-ver"' in src


def test_e4_admin_health_exposes_running_version():
    """api_admin_health must include netgen_version +
    netgen_running_version + netgen_restart_pending in its
    payload so the Server card can render drift."""
    src = _read("run_tgen_server.py")
    m = re.search(
        r"def api_admin_health\(\)[\s\S]+?return jsonify\(out\)",
        src,
    )
    assert m
    body = m.group(0)
    assert '"netgen_version"' in body
    assert '"netgen_running_version"' in body
    assert '"netgen_restart_pending"' in body


def test_e4_click_handler_posts_and_polls_health():
    """The button asks, restarts, and waits until a new process answers: the
    old one still answers for a moment."""
    out = run_page("""
        await t.click('#btn-restart-server');
        const q = t.question(), before = t.posts('/api/system/restart_service').length;
        await t.click('#ask-ok');
        await t.advance(2000); const early = t.toasts().join();
        t.routes['GET /api/admin/health'] = 'down'; await t.advance(4000);
        const gone = t.text('#banner-conn-lost');
        const h = JSON.parse('%s'); h.service.pid = 101;
        t.routes['GET /api/admin/health'] = {json: h}; await t.advance(2000);
        return {q, before, early, gone, end: t.toasts().join(),
                off: t.$('#btn-restart-server').disabled};
    """ % json.dumps(health()), extra={
        "POST /api/system/restart_service": {"json": {"ok": True}}})
    assert out["q"].startswith("Restart netgen?") and out["before"] == 0
    assert "runs again" not in out["early"]
    assert "is restarting" in out["gone"]
    assert "netgen runs again" in out["end"] and out["off"] is False


def test_e4_running_version_drift_amber():
    """Installed and running version differ: the page says so in amber."""
    out = run_page("""
        return {row: t.$('#p-svc-running-ver .t-warn').textContent,
                pill: t.$('#p-svc-state').className, top: t.text('#status-line')};
    """, health_answer=health(netgen_version="1.3.0", problems=None,
                              netgen_restart_pending=True))
    assert out == {"row": "1.3.0 is installed. Restart netgen to use it.",
                   "pill": "pill warn", "top": "Ready, with warnings"}


# ─── version guard ───


def test_pyproject_version_at_least_0574():
    pyproject = (_REPO / "pyproject.toml").read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 374), (
        f"Version {m.group(1)} < 0.5.374"
    )


# ─── regression guards ───


def test_v0373_vrf_allocator_intact():
    """v0.5.373 D1 VRF allocator + persistence still there."""
    src = _read("utils/frr_docker.py")
    assert "v0.5.373 (audit vrf-table-id-collision)" in src
    assert "_vrf_allocated" in src


def test_v0372_c1_url_guard_intact():
    """Now in utils/server_login.py, see tests/test_client_login_token.py."""
    assert "server_login.install()" in _read("run_tgen_client.py")


def test_v0371_install_dpdk_marker_intact():
    dpdk = (_REPO / "resources" / "dpdk" / "install_dpdk.sh").read_text()
    assert "v0.5.371 (audit install-dpdk-must-not-fail)" in dpdk


def test_v0370_b8_health_running_version_still_there():
    """The /api/health running_version fields from v0.5.370 B8
    must still be present — E4 added them to /admin/health too."""
    src = _read("run_tgen_server.py")
    m = re.search(
        r"def api_health\(\)[\s\S]+?return jsonify\(\{[\s\S]+?\}\)",
        src,
    )
    body = m.group(0)
    assert '"running_version"' in body
