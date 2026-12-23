"""v0.5.379 — admin console: log tab dedupe + LLDP raw + Streams.

Continues v0.5.378's coverage-gap sweep with three more cards
+ finishes the log DOM dedupe that v0.5.378 started with just a
source label.

  H1  Full log DOM dedupe. Adds a tab bar (DPDK / RDMA /
      Upgrade) above the shared <pre id="log">. New per-source
      `_logBuffers` state so tab switches restore the correct
      buffer instead of stomping. Existing pollers still write
      to `$('log').textContent` but now also mirror into their
      source key so a tab switch has content to restore.
  H2  LLDP Raw card. Wires /api/admin/lldp_raw (v0.5.86). Shows
      raw lldpcli JSON so operators can inspect the actual
      neighbor frames when the parsed LLDP column looks wrong.
  H3  Streams overview card. Wires /api/streams/stats. Read-only
      compact table of running streams (name, iface, engine,
      TX rate, TX count, RX count). Fills the biggest coverage
      gap operators flagged: /admin shows systems state but not
      what traffic is actually running.

All sites carry marker `v0.5.379 (audit ...)`.
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

from tests._admin_page import health, run_page, stream

_TABS = {
    "GET /api/admin/install_dpdk/log": {
        "json": {"running": True, "tail": "dpdk text", "log_size": 9}},
    "GET /api/admin/install_rdma/log": {
        "json": {"running": False, "log": "rdma text"}},
}

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))


def _read(rel: str) -> str:
    return (_REPO / rel).read_text()


# ─── AST sanity ───


def test_ast_parses():
    ast.parse(_read("run_tgen_server.py"))


# ─── H1: Log tab dedupe ───


def test_h1_tab_bar_html_present():
    src = _read("run_tgen_server.py")
    for _tab_key in ('data-source="dpdk"',
                     'data-source="rdma"',
                     'data-source="upgrade"'):
        assert _tab_key in src, f"tab bar missing {_tab_key}"


def test_h1_each_install_keeps_its_own_log():
    """Looking at another log while an install runs must not mix the two,
    and coming back shows all of the first one."""
    out = run_page("""
        const seen = [t.$('#log').textContent];
        await t.click('.log-tab[data-source="rdma"]'); seen.push(t.$('#log').textContent);
        t.routes['GET /api/admin/install_dpdk/log'].json = {running: true, tail: ' more', log_size: 14};
        await t.advance(2000); seen.push(t.$('#log').textContent);
        await t.click('.log-tab[data-source="dpdk"]'); seen.push(t.$('#log').textContent);
        return seen;
    """, health_answer=health(install_running=True), extra=_TABS)
    assert out == ["dpdk text", "rdma text", "rdma text", "dpdk text more"]


def test_h1_tab_click_switches_source():
    out = run_page("""
        await t.click('.log-tab[data-source="rdma"]');
        return {on: t.all('.log-tab').filter(b => b.getAttribute('aria-pressed') === 'true').map(b => b.dataset.source),
                says: t.text('#install-status')};
    """, extra=_TABS)
    assert out == {"on": ["rdma"], "says": "Log of the last RDMA install."}


# ─── H2: LLDP Raw ───


def test_h2_html_elements_present():
    src = _read("run_tgen_server.py")
    for _id in ("btn-lldp-raw", "lldp-raw-view"):
        assert f'id="{_id}"' in src


def test_h2_handler_fetches_endpoint():
    """JSON is shown with line breaks; other text as it came."""
    for raw, shown in (('{"lldp":{"a":1}}', '{\n  "lldp": {\n    "a": 1'),
                       ("not json", "not json")):
        out = run_page("""
            await t.click('#btn-lldp-raw');
            const v = t.$('#lldp-raw-view'); return [v.hidden, v.textContent];
        """, extra={"GET /api/admin/lldp_raw": {
            "json": {"returncode": 0, "stdout": raw, "stderr": ""}}})
        assert out[0] is False and out[1].startswith(shown)


def test_h2_endpoint_still_viewer_gated():
    """Regression: endpoint stays viewer-role. No security
    escalation from v0.5.375 sweep."""
    src = _read("run_tgen_server.py")
    m = re.search(
        r'@app\.route\("/api/admin/lldp_raw"[\s\S]{0,200}?'
        r'@require_role\(\s*[\'"]viewer[\'"]\s*\)',
        src,
    )
    assert m, "/api/admin/lldp_raw lost its viewer gate"


# ─── H3: Streams card ───


def test_h3_handler_fetches_endpoint():
    """The list comes in `active_streams`. Reading another field showed
    "No active streams" while traffic was running."""
    out = run_page("""
        return {asked: t.calls.some(c => c.path === '/api/streams/stats?status=Running'),
                head: t.all('#streams-table-wrap th').map(x => x.textContent),
                rows: t.all('#streams-table-wrap tbody tr').map(r => r.children.map(c => c.textContent.trim())),
                count: t.text('#streams-count')};
    """, streams=[stream("web", tx_rate=1500, tx_count=20000, rx_count=19999)])
    assert out["asked"] and out["count"] == "1 running"
    assert out["head"] == ["Stream", "Card", "Engine", "Packets per second",
                           "Sent", "Received"]
    assert out["rows"] == [["web", "ens2f0", "Scapy", "1,500", "20,000",
                            "19,999"]]


def test_h3_escape_helper_defined():
    """Stream names come from users, so they are escaped."""
    assert run_page("return escapeHtml(`<&>\"'`)") == "&lt;&amp;&gt;&quot;&#39;"
    out = run_page("return t.$('#streams-table-wrap').innerHTML",
                   streams=[stream('<img src=x onerror="a()">')])
    assert "<img" not in out and "&lt;img" in out


def test_h3_bounded_row_count():
    """200 rows at most, so 10k streams can't lock up the browser. The page
    says that there are more."""
    out = run_page("""
        return {rows: t.all('#streams-table-wrap tbody tr').length,
                count: t.text('#streams-count'), note: t.text('#streams-table-wrap .note')};
    """, streams=[stream(f"s{i}") for i in range(250)])
    assert out == {"rows": 200, "count": "250 running",
                   "note": "Showing the first 200 of 250."}


# ─── version guard ───


def test_pyproject_version_at_least_0579():
    pyproject = (_REPO / "pyproject.toml").read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 379), (
        f"Version {m.group(1)} < 0.5.379"
    )


# ─── regression guards ───


def test_v0378_cache_flush_intact():
    src = _read("run_tgen_server.py")
    assert 'id="btn-cache-flush"' in src


def test_v0378_journal_intact():
    src = _read("run_tgen_server.py")
    assert 'id="btn-refresh-journal"' in src


def test_v0374_restart_server_intact():
    src = _read("run_tgen_server.py")
    assert 'id="btn-restart-server"' in src
