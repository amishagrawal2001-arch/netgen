"""The pop-out of the install log has to be readable.

Two older reports, both from the time when it shared its text with the log
in the install window:

  * It had a dark background of its own, and black text on it: only the
    coloured lines could be seen.
  * It had a slightly larger font, while the line heights were computed for
    the other one: the lines overlapped.

It now has a text of its own (see test_install_window_log.py for what it
shows and how it scrolls). These tests keep the two mistakes from coming
back, with the real window instead of its source text.
"""
from __future__ import annotations

from tests.install_window_helpers import run

_POPOUT = r"""
dlg = open_window()
dlg._append_log('[INFO] plain text\n' * 40)
dlg._toggle_log_popout()
pump()
window = dlg._log_popout
view = window.findChild(QPlainTextEdit)
"""


def test_plain_text_can_be_read_on_the_background():
    run(_POPOUT + r"""
image = view.viewport().grab().toImage()
seen = {}
for x in range(0, 150):
    for y in range(0, 100):
        c = image.pixelColor(x, y).lightness()
        seen[c] = seen.get(c, 0) + 1
background = max(seen, key=seen.get)
assert max(abs(c - background) for c in seen) > 150, 'text and background look the same'
inline = dlg.log_view.viewport().grab().toImage()
assert image.pixelColor(400, 5) == inline.pixelColor(400, 5), 'another background'
""")


def test_same_font_and_no_overlapping_lines():
    run(_POPOUT + r"""
assert view.font().pixelSize() == dlg.log_view.font().pixelSize() == 11
assert view.font().family() == dlg.log_view.font().family()
block, end = view.document().firstBlock(), 0
while block.isValid():
    box = view.blockBoundingGeometry(block)
    assert box.top() >= end - 0.5, (block.blockNumber(), box.top(), end)
    assert box.height() >= view.fontMetrics().height() - 1
    end, block = box.bottom(), block.next()
""")
