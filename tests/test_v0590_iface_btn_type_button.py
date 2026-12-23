"""v0.5.90 hot-fix — `type="button"` on iface lifecycle buttons.

Operator on srv06:

  "seems entire page is getting refreshed, when trying interface
   related activity up/down/reset... etc."

A `<button>` with no explicit `type` defaults to `type="submit"`.
If any ancestor element is a `<form>` (or some browser quirk
treats the click as a navigation), the click triggers form
submission which navigates the browser to the action URL,
reloading the whole page.

Even though the admin console doesn't currently wrap the iface
table in a form, this is brittle — any future surface adding
a form for IP management, modal dialogs, etc. would re-trigger
the page-reload bug. Defensively set `type="button"` on every
lifecycle button + add `ev.preventDefault()` + `ev.stopPropagation()`
in the click handler.

Secondary fix: the v0.5.88 disabled-state code emitted a
DUPLICATE `style=""` attribute on the button. HTML5 parser
silently drops the second one, so dimmed/disabled buttons
weren't actually dimmed. Collapsed to a single style attr.
"""
from __future__ import annotations

import re
from pathlib import Path

from tests._admin_page import card, page, run_page


_REPO = Path(__file__).resolve().parents[1]


def test_all_lifecycle_buttons_have_type_button():
    """Every button that does not send a form has `type="button"`, so a
    click never reloads the page."""
    out = run_page("""
        return t.all('button').map(b => [b.getAttribute('type'), b.closest('form') !== null, b.textContent.trim()]);
    """, cards=[card()])
    assert len(out) > 20
    for kind, in_form, text in out:
        assert kind == "button" or (kind == "submit" and in_form), text


def test_no_duplicate_attribute_on_a_button():
    """v0.5.88 emitted `style="..." disabled style="..."`: browsers drop
    the second one silently."""
    tags = re.findall(r"<button\s[^>]*>", run_page(
        "return t.$('#iface-table-wrap').innerHTML",
        cards=[card(link="up"), card("ens2f1", "0000:3b:00.1", link="down")]))
    assert len(tags) >= 10
    for tag in tags:
        names = re.findall(r'\s([\w-]+)(?==")', tag)
        assert len(names) == len(set(names)), tag


def test_forms_do_not_reload_the_page():
    """The three forms stop the browser from sending them itself."""
    out = run_page("""
        return ['signin', 'hp-form', 'ip-modal-form'].map(i => t.$('#' + i).dispatch('submit').defaultPrevented);
    """)
    assert out == [True, True, True]


def test_dim_style_uses_cursor_not_allowed():
    """A button that is off looks off, the red one included."""
    css = page()
    rule = re.search(r"button:disabled \{([^}]*)\}", css).group(1)
    assert "cursor: not-allowed" in rule
    assert "button.danger.solid:enabled {" in css


def test_pyproject_version_at_least_0590():
    pyproject = (_REPO / "pyproject.toml").read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 90)
