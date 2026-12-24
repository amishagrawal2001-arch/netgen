"""v0.5.89 hot-fix: TDZ ReferenceError on `link` in iface table
render.

Operator on srv06 (Jun 10 2026):

  "post upgrade Error: ReferenceError: Cannot access 'link'
   before initialization"

v0.5.88 added a `lifecycleBtn` block for the Up/Down/Reset
buttons that reads `link.carrier === true` — but `const link =
i.link || {}` is declared further down in the same row-render
function. JavaScript `const`/`let` has a temporal-dead-zone:
referencing the variable before its declaration line throws
ReferenceError at runtime. node --check (syntactic) does NOT
catch this — only the browser triggered it.

Fix: read `(i.link || {}).carrier === true` directly in the
lifecycleBtn block. No dependency on declaration order.
"""
from __future__ import annotations

import re
from pathlib import Path

from tests._admin_page import card, run_page


_REPO = Path(__file__).resolve().parents[1]


def test_a_row_is_drawn_whatever_the_link_field_holds():
    """v0.5.88 used a name before it was set, and no row was drawn at all.
    Each form of `link` that a server can send must give a row with its
    buttons."""
    for link in ({"carrier": True, "speed_mbps": 100000}, {}, None, "up",
                 "down", "unknown"):
        out = run_page("""
            return [t.all('#iface-table-wrap tbody tr').length,
                    t.all('button[data-act="reset"]').length, t.warnings];
        """, cards=[card(link=link)])
        assert out == [1, 1, []], link


    # If link_idx < life_idx later, the (i.link || {}) form is
    # still valid; the test just stops being a regression guard.


def test_pyproject_version_at_least_0589():
    pyproject = (_REPO / "pyproject.toml").read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 89)
