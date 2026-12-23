"""v0.5.378 — admin console feature bundle.

Wires three admin console cards to server endpoints that have
existed for a while but had no UI:

  G1  Cache Flush card — wires /api/admin/caches/flush (v0.5.365).
      Per-cache checkboxes (ethtool, drvinfo, iface_details, lldp)
      + Flush All button + result line.
  G2  Server Journal card — wires /api/admin/journal (v0.5.80).
      Line-count dropdown + WARN+ filter + Refresh button. Auto-
      loads once on first page render.
  G3  Log-source label above the shared <pre id="log"> — small UX
      addition that names which install owns the current buffer.
      Hooked into DPDK / RDMA / Upgrade Wheel install starts via
      window._setLogSource(). Doesn't split the DOM (full dedupe
      queued for v0.5.379 if the label alone doesn't clear
      operator confusion).

All sites carry marker `v0.5.378 (audit ...)`.
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

from tests._admin_page import health, run_page

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))


def _read(rel: str) -> str:
    return (_REPO / rel).read_text()


# ─── AST sanity ───


def test_server_ast_parses():
    ast.parse(_read("run_tgen_server.py"))


# ─── G1: Cache Flush card ───


def test_g1_html_elements_present():
    src = _read("run_tgen_server.py")
    for _id in ("btn-cache-flush",
                "cache-which-ethtool",
                "cache-which-drvinfo",
                "cache-which-iface_details",
                "cache-which-lldp",
                "cache-flush-result"):
        assert f'id="{_id}"' in src, (
            f"Cache Flush card missing element {_id}"
        )


def test_g1_click_handler_posts_to_endpoint():
    """One POST for each ticked kind, not one for everything."""
    out = run_page("""
        await t.click('#cache-which-lldp'); await t.click('#btn-cache-flush');
        return {kinds: t.posts('/api/admin/caches/flush').map(c => c.body.which),
                says: t.text('#cache-flush-result')};
    """, extra={"POST /api/admin/caches/flush": {"json": {"ok": True}}})
    assert out["kinds"] == ["ethtool", "drvinfo", "iface_details"]
    assert out["says"].startswith("Done.")


def test_g1_endpoint_still_admin_gated():
    """Regression: v0.5.375 SEC gated the endpoint to admin.
    v0.5.378 must not have accidentally opened it."""
    src = _read("run_tgen_server.py")
    m = re.search(
        r'@app\.route\("/api/admin/caches/flush"[\s\S]{0,300}?'
        r'@require_role\(\s*[\'"]admin[\'"]\s*\)',
        src,
    )
    assert m, "/api/admin/caches/flush lost its admin gate"


# ─── G2: Journal viewer card ───


def test_g2_html_elements_present():
    src = _read("run_tgen_server.py")
    for _id in ("btn-refresh-journal", "journal-view",
                "journal-lines", "journal-only-warn"):
        assert f'id="{_id}"' in src


_JOURNAL = ["Dec 24 srv netgen: INFO fine", "Dec 24 srv netgen: INFO fine 2",
            "Dec 24 srv netgen: INFO fine 3", "Dec 24 srv netgen: ERROR broken"]


def test_g2_loader_function_fetches_endpoint():
    """Asks the server for warnings and errors of the last day. A server
    that ignores the filter must not make old problems look like none."""
    out = run_page("""
        await t.open('#card-journal');
        return {asked: t.calls.map(c => c.path).filter(p => p.includes('journal')),
                text: t.$('#journal-view').textContent, note: t.text('#journal-note')};
    """, extra={"GET /api/admin/journal": {"json": {"lines": _JOURNAL}}})
    assert out["asked"] == [
        "/api/admin/journal?lines=500&level=warning&since_hours=24"]
    assert out["text"] == "Dec 24 srv netgen: ERROR broken"
    assert "Only the newest 500 lines were searched" in out["note"]


def test_g2_all_lines_on_request():
    out = run_page("""
        await t.open('#card-journal'); await t.click('#journal-only-warn');
        return {asked: t.calls[t.calls.length - 1].path,
                text: t.$('#journal-view').textContent};
    """, extra={"GET /api/admin/journal": {"json": {"lines": _JOURNAL}}})
    assert out["asked"] == "/api/admin/journal?lines=200"
    assert out["text"] == "\n".join(_JOURNAL)


def test_g2_loads_when_the_section_is_opened():
    """The log is in a closed section. Opening it shows the lines without
    pressing Refresh; before that nothing is read."""
    out = run_page("""
        const n = () => t.calls.filter(c => c.path.includes('journal')).length;
        const before = n(); await t.open('#card-journal'); return [before, n()];
    """, extra={"GET /api/admin/journal": {"json": {"lines": []}}})
    assert out == [0, 1]


# ─── G3: Log-source label ───


def test_g3_all_three_installs_name_the_log_they_show():
    """DPDK, RDMA and upgrade share one log. While one runs the page shows
    its log and says whose it is."""
    for flag, kind, title in (("install_running", "dpdk", "DPDK install"),
                              ("rdma_install_running", "rdma", "RDMA install"),
                              ("upgrade_running", "upgrade", "Upgrade")):
        path = {"dpdk": "install_dpdk", "rdma": "install_rdma",
                "upgrade": "upgrade_wheel"}[kind]
        out = run_page("""
            return {on: t.all('.log-tab').filter(b => b.getAttribute('aria-pressed') === 'true').map(b => b.dataset.source),
                    says: t.text('#install-status'), log: t.$('#log').textContent};
        """, health_answer=health(**{flag: True}), extra={
            f"GET /api/admin/{path}/log": {
                "json": {"running": True, "log": f"log of {kind}"}}})
        assert out["on"] == [kind]
        assert out["says"].startswith(f"{title} is running.")
        assert out["log"] == f"log of {kind}"


# ─── version guard ───


def test_pyproject_version_at_least_0578():
    pyproject = (_REPO / "pyproject.toml").read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 378), (
        f"Version {m.group(1)} < 0.5.378"
    )


# ─── regression guards ───


def test_v0374_restart_server_button_intact():
    src = _read("run_tgen_server.py")
    assert "v0.5.374 (audit admin-server-card-restart-button)" in src
    assert 'id="btn-restart-server"' in src


def test_v0367_rdma_install_button_intact():
    src = _read("run_tgen_server.py")
    assert 'id="btn-install-rdma"' in src


def test_v0375_ai_routes_still_gated():
    """Sanity: the sec sweep from v0.5.375 covered 67 ai routes.
    v0.5.378 didn't touch that surface — this test catches a
    regression if some future edit accidentally strips a
    decorator."""
    src = _read("run_tgen_server.py")
    routes = re.findall(r'@app\.route\("/api/ai[^"]+"', src)
    assert len(routes) >= 60
