"""v0.5.65 — LOW polish: operstate casing parity, visibility-
aware polling, iface table overflow, accessible pill glyphs.

From the original audit LOW list:

* `/api/admin/interface_ips` returned `UP/DOWN/UNKNOWN`
  uppercase. v0.5.43 standardised `/api/interfaces` on
  lowercase. Clients comparing case-sensitively broke against
  one or the other.

* `setInterval(refreshHealth, 30000)` kept polling even when
  the admin tab was backgrounded. Wasteful on battery, and on
  busy operators' workstations the background polling collided
  with foreground tabs' fetches.

* iface table is 8 columns wide; on a 13" laptop split-screen
  the action button column got squeezed and `Bind to DPDK` /
  `Unbind` wrapped or pushed off-screen.

* `pill` was color-only — deuteranopic operators couldn't
  visually distinguish ok / warn / bad. No glyph prefix, no
  aria-label.
"""
from __future__ import annotations

import re
from pathlib import Path

from tests._admin_page import card, page, run_page


_SERVER = Path(__file__).resolve().parents[1] / "run_tgen_server.py"


def _src() -> str:
    return _SERVER.read_text()


def test_interface_ips_operstate_lowercase():
    """The /api/admin/interface_ips response must lowercase the
    operstate to match /api/interfaces."""
    src = _src()
    # Locate the operstate assignment.
    m = re.search(
        r"out\[name\]\s*=\s*\{[\s\S]+?[\"']operstate[\"']\s*:\s*([^,\n]+)",
        src,
    )
    assert m, "interface_ips operstate write not located"
    expr = m.group(1).strip().rstrip(",}")
    assert ".lower()" in expr, (
        "operstate not lowercased — clients comparing across "
        "endpoints still break"
    )


def test_refresh_health_setinterval_checks_visibility():
    """A hidden tab does not keep asking the server."""
    count = "t.calls.filter(c => c.path === '/api/admin/health').length"
    out = run_page(f"""
        const a = {count}; await t.advance(35000); const b = {count};
        document.visibilityState = 'hidden'; await t.advance(120000);
        return [b - a, {count} - b];
    """)
    assert out == [1, 0]


def test_visibilitychange_resumes_immediately():
    """Coming back to the tab shows fresh values at once."""
    count = "t.calls.filter(c => c.path === '/api/admin/health').length"
    out = run_page(f"""
        const a = {count};
        for (const fn of document.listeners.visibilitychange) fn();
        await t.settle(); return {count} - a;
    """)
    assert out == 1


def test_iface_table_wrapped_in_overflow_div():
    """A narrow window scrolls the table, and a phone shows each card as a
    block, so the buttons are never cut off."""
    assert run_page("return t.$('#iface-table-wrap table').parent.className",
                    cards=[card()]) == "scroll"
    css = page()
    assert ".scroll { overflow-x: auto; }" in css
    phone = css[css.index("@media (max-width: 760px)"):]
    assert "table.stack thead, table.stack colgroup { display: none; }" in phone


def test_every_pill_says_its_state_in_words():
    """Colour alone is lost on colour-blind people and screen readers, so
    each pill has text."""
    out = run_page("return t.all('.pill').map(p => p.textContent.trim())",
                   cards=[card()])
    assert len(out) >= 6
    assert all(len(text) > 1 for text in out), out


def test_pyproject_version_at_least_0565():
    pyproject = (
        Path(__file__).resolve().parents[1] / "pyproject.toml"
    ).read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 65), (
        f"Version {m.group(1)} < 0.5.65"
    )
