"""v0.5.94 — audit batch 3: toast + drawer UX.

  H9 — Sticky error-toast regex was `/^(failed:|✗ |⚠ )/i`.
        Most callers say `toast('X request failed: ' + e)` which
        starts with "X request failed:" not "Failed:" — so the
        sticky check missed and the error auto-dismissed in 3s.
        Operator walked away assuming success.

  H10 — Open ℹ️ Details drawer was destroyed on every refresh.
        `refreshInterfaces()` replaces `wrap.innerHTML` so the
        drawer sibling row vanishes 700ms after the operator
        clicks any lifecycle button — the diagnostic tool blew
        itself away during the diagnosis it was built for.

  M7 — Down/Reset confirm was bare `Bring down ens6np0?`. Bind
        already enriches with IP-count + stream-count summary;
        bringing down a NIC running streams is equally
        disruptive. Same shape now.

  M8 — Lifecycle buttons (↑/↓/↻/💡/ℹ️) had no `aria-label`.
        Screen readers announced "up arrow button" with no
        context.

  L5 — v0.5.88's `confirm(`${data.error}\\n\\nForce ${action}
        anyway?`)` used `\\n` which in the raw-string-served
        template is literal `\n` text, not a newline. Operator
        saw the warning + force-prompt on one squashed line.
"""
from __future__ import annotations

import re
from pathlib import Path

from tests._admin_page import card, page, run_page, stream


_REPO = Path(__file__).resolve().parents[1]


# ─── H9: sticky toast regex matches " failed:" anywhere ───


def test_failure_message_stays():
    """An error must not vanish before it is read, however it is worded."""
    out = run_page("""
        await t.click('button[data-act="reset"]'); await t.click('#ask-ok');
        await t.advance(60000); return t.toasts();
    """, cards=[card()], extra={"POST /api/admin/iface/ens2f0/reset": {
        "status": 500, "json": {"error": "ip link: no such device"}}})
    assert out == ["ip link: no such deviceClose"]


# ─── H10: drawer restored after refresh ───


def test_refresh_interfaces_restores_open_drawers():
    """Drawing the table again keeps open details and open menus open, and
    the focus on its button."""
    out = run_page("""
        await t.click('button[data-key="ens2f1:details"]');
        await t.open('details[data-more="ens2f0"]');
        t.$('button[data-key="ens2f1:details"]').focus();
        await refreshInterfaces(); await t.settle();
        return [t.all('.details-row').length, t.$('details[data-more="ens2f0"]').open,
                t.$('details[data-more="ens2f1"]').open, document.activeElement.dataset.key];
    """, cards=[card(), card("ens2f1", "0000:3b:00.1")], extra={
        "GET /api/admin/iface/ens2f1/details": {"json": {"sections": {}}}})
    assert out == [1, True, False, "ens2f1:details"]


def test_the_menu_of_a_card_lies_over_the_table():
    """"More" grew inside its cell: the column got wider and all others
    narrower, down to a header that read "Traffi c"."""
    css = page()
    wide = css[css.index("@media (min-width: 761px)"):css.index("/* Narrow screens")]
    assert "table-layout: fixed" in wide
    assert re.search(r"\.more-menu \{\s+position: fixed", wide)
    out = run_page("""
        const menu = (n) => t.$(`details[data-more="ens2f${n}"]`), out = {};
        const place = (n, rect) => {
          menu(n).querySelector('summary').rect = rect;
          menu(n).querySelector('.more-menu').rect = { left: 0, top: 0, right: 150, bottom: 160 };
        };
        const at = (n) => { const s = menu(n).querySelector('.more-menu').style; return [s.left, s.top]; };
        place(0, { left: 1100, top: 300, right: 1140, bottom: 330 });
        await t.open('details[data-more="ens2f0"]'); out.below = at(0);
        place(0, { left: 1200, top: 700, right: 1240, bottom: 730 });
        placeMore(); out.above = at(0);
        await t.click(menu(1).querySelector('summary')); out.other = [menu(0).open, menu(1).open];
        await t.open('details[data-more="ens2f1"]');
        await t.click('button[data-key="ens2f1:flash"]'); out.chosen = [menu(1).open, document.activeElement.dataset.key];
        await t.open('details[data-more="ens2f0"]'); await t.click('h1'); out.elsewhere = menu(0).open;
        await t.open('details[data-more="ens2f0"]'); t.$('h1').dispatch('keydown', { key: 'Escape' }); out.escape = menu(0).open;
        out.kept = [...openMore];
        return out;
    """, cards=[card(), card("ens2f1", "0000:3b:00.1")], extra={
        "POST /api/admin/iface/ens2f1/flash": {"json": {"success": True}}})
    assert out["below"] == ["1100px", "332px"]
    assert out["above"] == ["1110px", "538px"]     # inside the window
    assert out["other"] == [False, False]           # the browser opens the clicked one
    assert out["chosen"] == [False, "ens2f1:more"]
    assert out["elsewhere"] is False and out["escape"] is False and out["kept"] == []


def test_on_a_narrow_screen_the_menu_is_a_part_of_the_row():
    out = run_page("""
        innerWidth = 400;
        await t.open('details[data-more="ens2f0"]'); await t.click('h1');
        const m = t.$('details[data-more="ens2f0"]'); return [m.open, m.querySelector('.more-menu').style];
    """, cards=[card()])
    assert out == [True, {}]


# ─── M7: enriched down/reset confirm ───


def test_down_reset_confirm_enriched_with_ips_and_streams():
    """Both questions say what is lost."""
    for action in ("down", "reset"):
        out = run_page("""
            await t.click('button[data-act="%s"]'); return t.question();
        """ % action, cards=[card()], streams=[stream()],
            ips={"ens2f0": {"ipv4": ["10.0.0.1/24"], "ipv6": []}})
        assert "1 address on it goes away." in out
        assert "1 running stream on it stops." in out


# ─── M8: aria-label on lifecycle buttons ───


def test_lifecycle_buttons_have_aria_label():
    """A screen reader hears which card a button belongs to."""
    out = run_page("""
        return t.all('button[data-act]').map(b => [b.dataset.act, b.getAttribute('aria-label')]);
    """, cards=[card()])
    assert len(out) >= 6
    for action, label in out:
        assert label.endswith(": ens2f0") and len(label) > 12, action


# ─── L5: literal \n confirm bug ───


def test_question_keeps_its_sentences_apart():
    """Each line of a question is a paragraph; "\\n" is never shown."""
    out = run_page("""
        await t.click('button[data-act="reset"]');
        return [t.all('#ask-body p').length + t.all('#ask-body li').length, t.question()];
    """, cards=[card()], streams=[stream()])
    assert out[0] >= 2 and "\\n" not in out[1]


# ─── Version ───


def test_pyproject_version_at_least_0594():
    pyproject = (_REPO / "pyproject.toml").read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 94)
