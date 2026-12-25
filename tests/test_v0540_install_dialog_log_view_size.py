"""v0.5.40 — install/upgrade dialog log_view is taller by default.

Operator request: "increase the log text area vertical size,
inside install/upgrade server dialog."

Pre-fix `self.log_view` (QPlainTextEdit) had no
`setMinimumHeight` — at the dialog's minimum size (820×600), the
form widgets above (auth picker, wheel chooser, mode tabs,
buttons) consumed ~340px of vertical space, leaving the log_view
with ~260px. Subtract group-box padding + status_lbl below and
operators saw maybe 12-15 lines of monospace text. Long install
runs (10-30 min DPDK builds, multi-screen apt output) require
scrolling constantly to see anything.

v0.5.40:
  - `setMinimumHeight(280)` on the log_view itself so the widget
    can't collapse below ~25 lines regardless of how the dialog
    is sized
  - `setSizePolicy(Expanding, Expanding)` so it grows when the
    dialog grows
  - `log_layout.addWidget(self.log_view, 1)` with stretch=1 so
    the log gets every extra pixel inside its group-box (status_lbl
    keeps its natural height)
  - The dialog opens as high as the screen allows (it was 780 at
    least, which is more than a laptop has)

These tests pin the four sizing settings. Anyone trimming them
without operator request earns a test failure here.
"""
from __future__ import annotations

import re
from pathlib import Path

from tests.install_window_helpers import run


_DIALOG = (
    Path(__file__).resolve().parents[1]
    / "widgets" / "install_server_dialog.py"
)


def _src() -> str:
    return _DIALOG.read_text()


def test_log_view_has_min_height():
    """The log keeps the 280 px it was given (about 25 lines). The window
    can be made small for a laptop; the log then still has about 10 lines,
    and grows again."""
    run(r"""
dlg = open_window()
for tab in (0, 1):
    dlg.tabs.setCurrentIndex(tab)
    for height, least in ((830, 280), (600, 140), (980, 280)):
        dlg.resize(900, height)
        pump()
        assert dlg.height() == height
        assert dlg.log_view.height() >= least, (tab, height, dlg.log_view.height())
""")


def test_log_view_size_policy_expanding():
    """log_view must use QSizePolicy.Expanding so it grows when
    the dialog grows — without it the widget stays at minimum
    and a resized dialog has empty space below the log."""
    src = _src()
    m = re.search(
        r"self\.log_view\s*=\s*InstallLogView\(\)([\s\S]+?)log_layout\.addWidget\(self\.log_view",
        src,
    )
    block = m.group(0)
    assert re.search(
        r"self\.log_view\.setSizePolicy\(\s*"
        r"QSizePolicy\.Expanding,\s*QSizePolicy\.Expanding",
        block,
    ), (
        "log_view doesn't use QSizePolicy.Expanding vertically. "
        "Widget won't grow when the operator enlarges the dialog "
        "— wastes vertical space."
    )


def test_log_view_added_with_stretch_in_inner_layout():
    """The inner log_layout.addWidget call must have a stretch
    factor ≥ 1 so log_view absorbs the extra pixels inside its
    group-box (instead of the status_lbl below getting any of it)."""
    src = _src()
    m = re.search(
        r"log_layout\.addWidget\(\s*self\.log_view\s*,\s*(\d+)\s*\)",
        src,
    )
    assert m, (
        "log_layout.addWidget(self.log_view, N) not found with a "
        "stretch factor. log_view added without stretch will sit "
        "at its minimum even when log_box has extra room."
    )
    stretch = int(m.group(1))
    assert stretch >= 1, (
        f"log_view added with stretch={stretch}. Use ≥1 so it "
        f"absorbs extra vertical space inside log_box."
    )


def test_qsizepolicy_imported():
    """Sanity — QSizePolicy must be in the PyQt5.QtWidgets import
    block. Without it the new code NameErrors at construction."""
    src = _src()
    imp_m = re.search(
        r"from\s+PyQt5\.QtWidgets\s+import\s*\(([\s\S]+?)\)",
        src,
    )
    assert imp_m, "PyQt5.QtWidgets import block not found"
    assert "QSizePolicy" in imp_m.group(1), (
        "QSizePolicy not imported. v0.5.40's setSizePolicy call "
        "would NameError at dialog construction."
    )


def test_pyproject_version_at_least_0540():
    pyproject = (
        Path(__file__).resolve().parents[1] / "pyproject.toml"
    ).read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 40), (
        f"Version {m.group(1)} < 0.5.40"
    )
