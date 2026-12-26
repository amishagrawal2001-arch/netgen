"""v0.5.367 — /admin RDMA install button.

Operator on svl-d-ai-srv04 2026-09-20: the admin console's RDMA
Stack card showed missing kernel modules with a footnote pointing
at the desktop client or `install_rdma.sh` on the host, but there
was no one-click Install action in the console itself. The
endpoint `POST /api/admin/install_rdma` already existed (v0.5.27
extracted RDMA from install_dpdk); this ship wires a button to it
and pipes the log through the existing Install Log card.

### Fix shape

- `<button id="btn-install-rdma" hidden>` next to the RDMA Stack
  card header, matching the System Dependencies card's Refresh
  button placement.
- `loadHealth` reveals the button only when RDMA is unhealthy
  (perftest missing OR any module unloaded). On a fully-installed
  host the button stays hidden so operators aren't tempted to
  re-run.
- Click handler POSTs `/api/admin/install_rdma`, then polls
  `/api/admin/install_rdma/log` at 2s intervals, streaming the log
  into the shared `<pre id="log">` element. On completion (rc=0
  or non-zero), the poll stops, `install-status` reflects the
  outcome, and `loadHealth()` re-runs so the RDMA card updates
  itself.
"""
from __future__ import annotations

import sys
from pathlib import Path

from tests._admin_page import health, page, run_page

_RDMA_MISSING = {"rdma": {"perftest_installed": False}}
_RDMA_LOG = "GET /api/admin/install_rdma/log"


def _rdma_install(test, log):
    return run_page(test, health_answer=health(**_RDMA_MISSING), extra={
        "POST /api/admin/install_rdma": {"json": {"success": True}},
        _RDMA_LOG: log})

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))


def _src():
    return (_REPO / "run_tgen_server.py").read_text()


# --- HTML: button exists on the RDMA card ---


_BUTTON = ("const b = t.$('#btn-install-rdma'); "
           "return [b.hidden, b.textContent, b.className];")


def test_the_button_is_hidden_until_the_state_is_known():
    assert '<button type="button" id="btn-install-rdma" data-change hidden>' \
        in page()


def test_what_works_can_be_installed_again():
    """A user missed it: with everything there the card had no button."""
    assert run_page(_BUTTON) == [False, "Reinstall RDMA tools", "secondary"]
    # Not where the server itself can't use RDMA.
    assert run_page(_BUTTON, health_answer=health(
        rdma={"usable": False}))[0] is True


def test_reinstall_asks_and_sends_what_it_says():
    out = run_page("""
        await t.click('#btn-install-rdma'); const q = t.question();
        const ok = t.text('#ask-ok'); await t.click('#ask-ok');
        return {q, ok, sent: t.posts('/api/admin/install_rdma')[0].body,
                checked: t.calls.filter(c => c.path.includes('install_checks')).map(c => c.path)};
    """, extra={
        "GET /api/admin/install_checks/rdma?rebuild=1": {"json": {
            "can_start": True, "checks": [], "summary": "Fine."}},
        "POST /api/admin/install_rdma": {"json": {"started": True}},
        _RDMA_LOG: {"json": {"running": True, "log": "one"}}})
    assert (out["ok"], out["sent"]) == ("Reinstall", {"reinstall": True})
    assert "Reinstall RDMA tools on this server?" in out["q"]
    for text in ("again, in the version that is here", "RDMA tests that run now",
                 "opensm", "OFED"):
        assert text in out["q"], out["q"]
    assert len(out["checked"]) == 1 and "rebuild=1" in out["checked"][0]


# --- JS: reveal / hide logic follows RDMA health ---


def test_reveal_gated_on_perftest_and_modules_loaded():
    """Shown when the tools are missing, and also after half an install:
    tools there, a kernel module not loaded."""
    show = "return [t.$('#btn-install-rdma').hidden, t.text('#btn-install-rdma')]"
    assert run_page(show, health_answer=health(**_RDMA_MISSING)) == \
        [False, "Install RDMA tools"]
    partial = health(rdma={"modules_loaded": {"ib_uverbs": True,
                                              "rdma_cm": False}})
    assert run_page(show, health_answer=partial) == \
        [False, "Repair RDMA tools"]


# --- JS: click handler wires POST + polling ---


def test_click_handler_posts_install_rdma():
    """One POST, and the button is off while the install runs."""
    out = _rdma_install("""
        await t.click('#btn-install-rdma'); await t.click('#ask-ok');
        return {posts: t.posts('/api/admin/install_rdma').length,
                off: t.$('#btn-install-rdma').disabled};
    """, {"json": {"running": True, "log": "one"}})
    assert out == {"posts": 1, "off": True}


def test_click_handler_polls_log_at_2s_intervals():
    out = _rdma_install("""
        await t.click('#btn-install-rdma'); await t.click('#ask-ok');
        const n = () => t.calls.filter(c => c.path === '/api/admin/install_rdma/log').length;
        const first = n(); await t.advance(6000); return n() - first;
    """, {"json": {"running": True, "log": "one"}})
    assert out == 3


def test_click_handler_stops_poll_on_completion():
    """When the server says the install has ended, the page stops asking."""
    out = _rdma_install("""
        await t.click('#btn-install-rdma'); await t.click('#ask-ok');
        await t.advance(4000);
        const n = () => t.calls.filter(c => c.path === '/api/admin/install_rdma/log').length;
        const last = n(); await t.advance(20000);
        return {more: n() - last, says: t.text('#install-status'),
                off: t.$('#btn-install-rdma').disabled};
    """, [{"json": {"running": True, "log": "one"}},
          {"json": {"running": False, "return_code": 0, "log": "one two"}}])
    assert out == {"more": 0, "says": "RDMA install finished.", "off": False}


def test_click_handler_reruns_loadHealth_on_completion():
    """After the install the RDMA card shows the new state by itself."""
    out = _rdma_install("""
        await t.click('#btn-install-rdma'); await t.click('#ask-ok');
        t.routes['GET /api/admin/health'].json.rdma.perftest_installed = true;
        t.routes['GET /api/admin/install_rdma/log'] = {json: {running: false, return_code: 0, log: 'x'}};
        await t.advance(2000);
        return [t.text('#btn-install-rdma'), t.text('#p-rdma')];
    """, {"json": {"running": True, "log": "one"}})
    assert out == ["Reinstall RDMA tools", "Ready"]


def test_click_handler_confirms_before_install():
    """The question lists what changes on the host; Cancel sends nothing."""
    out = _rdma_install("""
        await t.click('#btn-install-rdma'); const q = t.question();
        await t.click('#ask-cancel');
        return {q, posts: t.posts('/api/admin/install_rdma').length};
    """, {"json": {"running": False}})
    assert out["posts"] == 0
    for text in ("1 to 3 minutes", "perftest", "kernel modules", "opensm",
                 "OFED"):
        assert text in out["q"]


def test_click_handler_shares_log_pane_with_dpdk_install():
    """One install log card, not two."""
    out = _rdma_install("""
        await t.click('#btn-install-rdma'); await t.click('#ask-ok');
        return t.$('#log').textContent;
    """, {"json": {"running": True, "log": "line one"}})
    assert out == "line one"


# --- Regression guards ---


def test_v0_5_27_install_rdma_endpoint_still_defined():
    """The click handler POSTs to `/api/admin/install_rdma`. That
    endpoint has to stay in place — the v0.5.367 fix is UI-only."""
    src = _src()
    assert "@app.route(\"/api/admin/install_rdma\", methods=[\"POST\"])" in src


def test_install_rdma_log_endpoint_still_defined():
    src = _src()
    assert "@app.route(\"/api/admin/install_rdma/log\", methods=[\"GET\"])" in src


def test_v0_5_74_rdma_card_state_render_still_intact():
    """Tools, modules, cards and ports are still shown beside the button."""
    out = run_page("return t.text('#card-rdma')", health_answer=health(
        rdma={"modules_loaded": {"ib_uverbs": True, "rdma_cm": False},
              "hca_count": 2, "ports_active": 1, "ports_total": 2}))
    assert "2 cards, 1 of 2 ports active" in out
    assert "Test toolsInstalled" in out
    assert "Not loaded: rdma_cm" in out


def test_ast_parses():
    import ast
    ast.parse(_src())
