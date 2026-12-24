"""v0.5.79 — toast queue, enriched bind confirm, IP modal a11y.

  - MEDIUM #5: toast() rewritten as a stacked queue (each call
    creates a child node in #toast-host). Sticky for failure
    messages (text starts with "Failed:" / "✗ " / "⚠ "),
    auto-dismissed after 3s for success.
  - MEDIUM #12: enriched bind confirm includes IP count + running
    stream count for the iface — pre-fix the operator only saw
    "It will become invisible to the kernel".
  - MEDIUM #7: IP modal a11y — Escape closes, Tab cycles
    inside, focus restored to the element that opened the
    modal on close, input auto-focused on open.
"""
from __future__ import annotations

import re
from pathlib import Path

from tests._admin_page import card, page, run_page, stream

_ASK_BIND = "await t.click('button[data-act=\"bind\"]'); return t.question();"


_REPO = Path(__file__).resolve().parents[1]
_SERVER = _REPO / "run_tgen_server.py"


def _src() -> str:
    return _SERVER.read_text()


# ─── Toast queue (MEDIUM #5) ───


def test_toast_uses_host_container():
    """Two messages stand next to each other; the second does not replace
    the first."""
    assert run_page("toast('one'); toast('two'); return t.toasts();") == \
        ["one", "two"]


def test_toast_sticky_pattern_for_failures():
    """An error stays until it is closed, and only four are kept."""
    out = run_page("""
        toast('it broke', true); await t.advance(600000);
        const kept = t.toasts(); await t.click('.toast button');
        const closed = t.toasts();
        for (let i = 0; i < 9; i++) toast('e' + i, true);
        return {kept, closed, many: t.toasts().length};
    """)
    assert out == {"kept": ["it brokeClose"], "closed": [], "many": 4}


def test_toast_auto_dismiss_for_success():
    out = run_page("""
        toast('done'); const a = t.toasts().length; await t.advance(5000);
        return [a, t.toasts().length];
    """)
    assert out == [1, 0]


# ─── Bind confirm enrichment (MEDIUM #12) ───


def test_bind_confirm_includes_ip_count():
    """The question says how many addresses go away with the card."""
    out = run_page(_ASK_BIND, cards=[card()], ips={"ens2f0": {
        "ipv4": ["10.0.0.1/24"], "ipv6": ["2001:db8::1/64"]}})
    assert "2 addresses on it go away." in out


def test_bind_confirm_includes_running_streams_count():
    """Streams that send or receive on the card count; one that has already
    stopped does not."""
    out = run_page(_ASK_BIND, cards=[card()], streams=[
        stream("a"), stream("b", interface="ens9", rx_interface="ens2f0"),
        stream("c", status="Stopped"), stream("d", interface="ens9")])
    assert "2 running streams on it stop." in out


# ─── IP modal a11y (MEDIUM #7) ───


def test_ip_modal_escape_closes():
    """The window is a <dialog> opened with showModal(): the browser closes
    it on Escape and keeps the focus inside."""
    assert '<dialog id="ip-modal"' in page()
    out = run_page("""
        const d = t.$('#ip-modal'); let modal = 0;
        const show = d.showModal; d.showModal = function () { modal++; show.call(this); };
        await t.click('button[data-act="ips"]'); return [modal, d.open];
    """, cards=[card()])
    assert out == [1, True]


def test_ip_modal_restores_focus_on_close():
    """Back to the button of that card, also when the table was drawn again
    meanwhile."""
    out = run_page("""
        await t.click('button[data-key="ens2f1:ips"]'); await refreshInterfaces();
        await t.click('#ip-modal-close'); return document.activeElement.dataset.key;
    """, cards=[card(), card("ens2f1", "0000:3b:00.1")])
    assert out == "ens2f1:ips"


def test_ip_modal_input_auto_focused_on_open():
    src = _src()
    idx = src.find("function openIpModal(")
    body = src[idx:idx + 2500]
    assert re.search(
        r"\$\('ip-modal-input'\)\.focus\(\)",
        body,
    ), "ip-modal-input not auto-focused on modal open"


# ─── Version ───


def test_pyproject_version_at_least_0579():
    pyproject = (_REPO / "pyproject.toml").read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 79)
