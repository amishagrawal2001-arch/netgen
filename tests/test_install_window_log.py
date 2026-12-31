"""The install log: it follows new lines, unless the user is reading.

Reported on a fresh install: the log jumped back to the top with every new
line, the pop-out did not scroll and did not show new lines, the pop-out
stayed in front of everything, and most lines were orange or red.

All of it with real scroll bars, clicks and colours, not with source text.
"""
from __future__ import annotations

from pathlib import Path

from tests.install_window_helpers import run

_LOG = r"""
def lines(first, count, text='line'):
    return ''.join('2026-12-23 12:36:34,344 - INFO - %s %d\n' % (text, i)
                   for i in range(first, first + count))

def at_bottom(view):
    bar = view.verticalScrollBar()
    return bar.maximum() > 0 and bar.value() == bar.maximum()

def top(view):
    return view.firstVisibleBlock().text()

def last_shown(view):
    # The newest line is really inside the visible part.
    block = view.document().lastBlock()
    box = view.blockBoundingGeometry(block).translated(view.contentOffset())
    return box.top() >= 0 and box.bottom() <= view.viewport().height() + 1

def user_scrolls(view, value):
    # What the wheel and the scroll bar's handle end up doing.
    view.verticalScrollBar().setValue(value)
    pump()

def click(view, x=60, y=90):
    QTest.mouseClick(view.viewport(), Qt.LeftButton, Qt.NoModifier, QPoint(x, y))
    pump()

def popout(dlg):
    dlg._toggle_log_popout()
    pump()
    window = dlg._log_popout
    return window, window.findChild(QPlainTextEdit)
"""


# ─────────────────────────────────────── issue 1: following the newest line


def test_new_lines_stay_in_view():
    run(r"""
dlg = open_window()
for n in range(20):
    dlg._append_log(lines(n * 20, 20))
    pump(1)
    if n > 3:
        assert at_bottom(dlg.log_view) and last_shown(dlg.log_view), n
assert dlg.log_view.document().lastBlock().text().endswith('line 399')
cursor = dlg.log_view.textCursor()
assert (cursor.anchor(), cursor.position()) == (0, 0), 'the log selected its own text'
""", _LOG)


def test_a_click_into_the_log_does_not_stop_it():
    """The bug: from the first click on, every new line scrolled back to
    the clicked one."""
    run(r"""
dlg = open_window()
view = dlg.log_view
dlg._append_log(lines(0, 200))
pump()
click(view)
where = view.textCursor().position()
assert 0 < where < view.document().characterCount() - 1
for n in range(10):
    dlg._append_log(lines(200 + n * 10, 10))
    pump(1)
    assert at_bottom(view) and last_shown(view), (n, view.verticalScrollBar().value())
assert view.textCursor().position() == where, 'the cursor was moved'
""", _LOG)


def test_the_cursor_at_the_end_stays_where_the_user_put_it():
    run(r"""
dlg = open_window()
view = dlg.log_view
dlg._append_log(lines(0, 100))
QTest.keyClick(view, Qt.Key_End, Qt.ControlModifier)
view.moveCursor(QTextCursor.End)
end = view.textCursor().position()
assert end == view.document().characterCount() - 1
dlg._append_log(lines(100, 50))
pump()
assert (view.textCursor().anchor(), view.textCursor().position()) == (end, end)
assert at_bottom(view)
# "Select all" is not made larger by new lines, also not when old lines go.
view.selectAll()
chosen = view.textCursor().selectedText()
dlg._append_log(lines(150, 20))
assert view.textCursor().selectedText() == chosen
dlg._append_log(lines(170, 4900))
assert view.blockCount() == 5000
assert chosen.endswith(view.textCursor().selectedText()) and view.textCursor().hasSelection()
""", _LOG)


def test_a_reader_who_scrolled_up_is_left_alone():
    run(r"""
dlg = open_window()
view = dlg.log_view
dlg._append_log(lines(0, 300))
pump()
click(view)
where = view.textCursor().position()
user_scrolls(view, 100)
assert top(view).endswith('line 100')
for n in range(10):
    dlg._append_log(lines(300 + n * 10, 10))
    pump(1)
    assert top(view).endswith('line 100'), top(view)
assert view.textCursor().position() == where
# Back at the end it follows again.
user_scrolls(view, view.verticalScrollBar().maximum())
dlg._append_log(lines(400, 30))
pump()
assert at_bottom(view) and last_shown(view)
""", _LOG)


def test_selected_text_stays_selected_and_in_place():
    run(r"""
dlg = open_window()
view = dlg.log_view
dlg._append_log(lines(0, 300))
pump()
port = view.viewport()
QTest.mousePress(port, Qt.LeftButton, Qt.NoModifier, QPoint(4, 40))
# Lines that come in while the button is down must not move the text away
# under the mouse.
before = top(view)
dlg._append_log(lines(300, 20))
pump()
assert top(view) == before, (before, top(view))
QTest.mouseMove(port, QPoint(200, 100))
QTest.mouseRelease(port, Qt.LeftButton, Qt.NoModifier, QPoint(200, 100))
pump()
if not view.textCursor().hasSelection():   # offscreen drags may be dropped
    cursor = view.cursorForPosition(QPoint(4, 40))
    cursor.movePosition(QTextCursor.Down, QTextCursor.KeepAnchor, 3)
    view.setTextCursor(cursor)
    pump()
chosen, place = view.textCursor().selectedText(), top(view)
assert chosen
dlg._append_log(lines(320, 100))
pump()
assert view.textCursor().selectedText() == chosen
assert top(view) == place, (place, top(view))
""", _LOG)


def test_the_reader_does_not_drift_when_old_lines_are_dropped():
    """The log keeps 5000 lines. Each new one then drops the oldest, and
    everything moves up by one."""
    run(r"""
dlg = open_window()
view = dlg.log_view
dlg._append_log(lines(0, 5000))
pump()
assert view.blockCount() == 5000
user_scrolls(view, 3000)
place = top(view)
for n in range(12):
    dlg._append_log(lines(5000 + n * 50, 50))
    pump(1)
    assert top(view) == place, (n, place, top(view))
assert view.blockCount() == 5000
# Read lines that are gone altogether: the oldest ones left are shown.
user_scrolls(view, 10)
dlg._append_log(lines(5600, 400))
pump()
assert view.verticalScrollBar().value() == 0, view.verticalScrollBar().value()
""", _LOG)


def test_long_wrapped_lines_and_a_resized_window():
    run(r"""
dlg = open_window()
view = dlg.log_view
for n in range(30):
    dlg._append_log(lines(n * 5, 5, 'word ' * 120))
    pump(1)
assert at_bottom(view) and last_shown(view)
for size in ((900, 1000), (1300, 800), (900, 780), (900, 600)):
    dlg.resize(*size)
    pump()
    assert at_bottom(view), size
user_scrolls(view, 40)
place = top(view)
dlg._append_log(lines(150, 40, 'word ' * 120))
pump()
assert top(view) == place
""", _LOG)


def test_jump_to_newest():
    run(r"""
from PyQt5.QtWidgets import QPushButton
dlg = open_window()
view = dlg.log_view
jump = [b for b in view.findChildren(QPushButton) if b.text().startswith('Jump to newest')][0]
assert not jump.isVisible()
dlg._append_log(lines(0, 300))
pump()
assert not jump.isVisible()
user_scrolls(view, 20)
assert jump.isVisible()
assert view.viewport().geometry().contains(jump.geometry()), 'button is cut off'
jump.click()
pump()
assert at_bottom(view) and not jump.isVisible()
dlg._append_log(lines(300, 50))
pump()
assert at_bottom(view)
""", _LOG)


def test_the_log_goes_on_while_the_window_is_closed():
    """Lines that come in then must be there, at the end, when it opens."""
    run(r"""
dlg = open_window()
view = dlg.log_view
dlg._append_log(lines(0, 200))
pump()
dlg.close()
pump()
assert not dlg.isVisible()
dlg._append_log(lines(200, 200, 'word ' * 60))
pump()
dlg.show()
pump()
assert view.document().lastBlock().text().endswith(' 399')
assert at_bottom(view) and last_shown(view)
""", _LOG)


def test_a_window_shown_again_is_full_of_lines():
    """It showed the newest line at the top and nothing below: while a text
    view is hidden, Qt has another idea of where its end is. The scroll
    bar was at its end all the same, so that alone proves nothing."""
    run(r"""
def check(view, why):
    page = view.verticalScrollBar().pageStep()
    shown = view.blockCount() - view.firstVisibleBlock().blockNumber()
    assert page > 10 and page - 2 <= shown <= page + 2, (why, shown, 'of', page)
    assert at_bottom(view) and last_shown(view), why
dlg = open_window()
dlg.resize(900, 780)
dlg._append_log(lines(0, 80))
pump()
window, view = popout(dlg)
check(dlg.log_view, 'open'); check(view, 'open')
# The pop-out was closed, the install window stayed.
for first, count in ((80, 1), (81, 59)):
    window.close()
    pump()
    dlg._append_log(lines(first, count))
    pump()
    assert popout(dlg)[1] is view
    check(view, 'pop-out opened again')
# Both were closed, and no line comes any more after that.
dlg.close()
for n in range(5):
    dlg._append_log(lines(140 + n * 20, 20))
    pump(1)
dlg.bring_forward()
pump()
check(dlg.log_view, 'install window opened again')
popout(dlg)
check(view, 'pop-out opened with it')
# With another size than before.
dlg.close()
dlg._append_log(lines(240, 60))
dlg.resize(1000, 1000)
dlg.show()
pump()
check(dlg.log_view, 'opened larger')
# A reader is still left alone.
user_scrolls(dlg.log_view, 50)
dlg.close()
dlg._append_log(lines(300, 60))
dlg.show()
pump()
assert top(dlg.log_view).endswith('line 50'), top(dlg.log_view)
""", _LOG)


def test_text_cut_anywhere_gives_the_same_lines():
    run(r"""
text = lines(0, 40).replace('INFO', 'WARNING') + '[client] installer exit rc=0\n'
whole = open_window()
whole._append_log(text)
pieces = open_window()
for i in range(0, len(text), 7):
    pieces._append_log(text[i:i + 7])
assert whole.log_view.toPlainText() == pieces.log_view.toPlainText() == text.rstrip('\n')
""", _LOG)


# ─────────────────────────────────────────── issues 2 and 3: the pop-out


def test_popout_shows_old_and_new_lines_and_scrolls():
    run(r"""
dlg = open_window()
dlg._append_log(lines(0, 150))
pump()
window, view = popout(dlg)
assert view.blockCount() == 150
assert at_bottom(view) and last_shown(view)
for n in range(23):
    dlg._append_log(lines(150 + n * 10, 10))
    pump(1)
    assert at_bottom(view) and last_shown(view), (
        n, view.blockCount(), view.verticalScrollBar().value(), view.verticalScrollBar().maximum())
assert view.blockCount() == 380
assert view.toPlainText() == dlg.log_view.toPlainText()
# A scroll bar that can be seen and used.
bar = view.verticalScrollBar()
assert bar.isVisible() and bar.width() >= 10, (bar.isVisible(), bar.width())
""", _LOG)


def test_each_view_has_its_own_place():
    run(r"""
dlg = open_window()
dlg._append_log(lines(0, 400))
pump()
window, view = popout(dlg)
user_scrolls(view, 50)
dlg._append_log(lines(400, 60))
pump()
assert top(view).endswith('line 50'), top(view)
assert at_bottom(dlg.log_view)
user_scrolls(dlg.log_view, 70)
user_scrolls(view, view.verticalScrollBar().maximum())
dlg._append_log(lines(460, 60))
pump()
assert at_bottom(view) and top(dlg.log_view).endswith('line 70')
""", _LOG)


def test_popout_has_the_same_colours_and_is_cleared_with_the_log():
    run(r"""
def colours(view):
    out, block = [], view.document().firstBlock()
    while block.isValid():
        it = block.begin()
        out.append((block.text(), it.fragment().charFormat().foreground().color().name()
                    if not it.atEnd() else ''))
        block = block.next()
    return out
dlg = open_window()
dlg._append_log('a\n[ERROR] b\n[WARN] c\n')
window, view = popout(dlg)
dlg._append_log('[ERROR] d\ninstaller exit rc=0\ne\n')
assert colours(view) == colours(dlg.log_view)
assert len({c for _, c in colours(view)}) == 4
dlg.log_view.clear()
assert view.toPlainText() == dlg.log_view.toPlainText() == ''
dlg._append_log('fresh\n')
assert view.toPlainText() == 'fresh' and view.blockCount() == 1
""", _LOG)


def test_popout_is_an_ordinary_window():
    """It was a dialog of the install window, which keeps it in front."""
    run(r"""
dlg = open_window()
window, view = popout(dlg)
assert window.isWindow() and window.parent() is None, window.parent()
assert not window.isModal()
kind = window.windowFlags() & Qt.WindowType_Mask
assert kind == Qt.Window, hex(int(kind))
assert not window.windowFlags() & Qt.WindowStaysOnTopHint
# Other windows can come in front of it, the install window too.
other = QWidget()
other.show()
for front in (other, dlg, window, dlg):
    front.raise_()
    front.activateWindow()
    pump()
    assert app.activeWindow() is front, front
# It does not keep the program alive on its own.
assert not window.testAttribute(Qt.WA_QuitOnClose)
# A second click brings the same one forward.
dlg._toggle_log_popout()
pump()
assert dlg._log_popout is window and app.activeWindow() is window
""", _LOG)


def test_closing_in_any_order():
    run(r"""
from PyQt5 import sip
def fresh():
    dlg = open_window()
    dlg._append_log(lines(0, 60))
    return (dlg,) + popout(dlg)

# The pop-out first, then lines, then the pop-out again.
dlg, window, view = fresh()
QTest.keyClick(window, Qt.Key_Escape)
pump()
assert not window.isVisible() and dlg.isVisible()
dlg._append_log(lines(60, 60))
again, view = popout(dlg)
assert again.isVisible() and view.blockCount() == 120 and at_bottom(view)
# The install window first: takes the pop-out along.
dlg.close()
pump()
assert not dlg.isVisible() and not again.isVisible()
# Reopened: it comes back when asked for.
dlg.show()
pump()
assert not again.isVisible()
assert popout(dlg)[0].isVisible()
# Deleted under it.
dlg, window, view = fresh()
sip.delete(dlg)
pump()
assert not window.isVisible()
# The pop-out deleted under the install window.
dlg, window, view = fresh()
sip.delete(window)
dlg._append_log(lines(60, 10))
pump()
assert dlg.log_view.blockCount() == 70
""", _LOG)


# ─────────────────────────────────────────────────── issue 4: colours

_DATA = Path(__file__).resolve().parent / "data"


def _colour_counts(path: Path) -> str:
    return run(r"""
from collections import Counter
dlg = open_window()
dlg._append_log(open(%r).read() + '\n')
seen, block = Counter(), dlg.log_view.document().firstBlock()
while block.isValid():
    if block.text().strip() and not block.begin().atEnd():
        brush = block.begin().fragment().charFormat().foreground()
        color = brush.color()
        if brush.style() == Qt.NoBrush or color.saturation() < 40:
            seen['plain'] += 1
        else:
            seen[{0: 'red', 1: 'amber', 2: 'green'}[min(2, color.hue() // 20)]] += 1
    block = block.next()
print(dict(sorted(seen.items())))
""" % str(path)).splitlines()[0]


def test_colours_of_the_reported_install():
    """The user's own log: 14 warnings, no error, one line that says it is
    done. Before: 40 green lines, amber and red ones that were no such
    thing, and warnings that looked like errors."""
    assert _colour_counts(_DATA / "install_log_wheel.txt") == (
        "{'amber': 14, 'green': 1, 'plain': 101}")


def test_colours_of_a_package_install():
    assert _colour_counts(_DATA / "install_log_package.txt") == (
        "{'amber': 1, 'green': 1, 'plain': 47}")


def test_colours_are_readable_in_light_and_dark():
    run(r"""
def luminance(c):
    parts = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4
             for x in (c.redF(), c.greenF(), c.blueF())]
    return 0.2126 * parts[0] + 0.7152 * parts[1] + 0.0722 * parts[2]
def contrast(a, b):
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)
def check(view, base):
    block, colours = view.document().firstBlock(), set()
    while block.isValid():
        c = block.begin().fragment().charFormat().foreground()
        shown = c.color() if c.style() != Qt.NoBrush else view.palette().color(QPalette.Text)
        assert contrast(shown, QColor(base)) >= 4.5, (base, block.text(), shown.name())
        colours.add(shown.name())
        block = block.next()
    assert len(colours) == 4, colours
def palette(base, text):
    p = QPalette()
    for role, c in ((QPalette.Base, base), (QPalette.Window, base),
                    (QPalette.Text, text), (QPalette.WindowText, text)):
        p.setColor(role, QColor(c))
    return p
TEXT = '[INFO] a\n[ERROR] b\n[WARNING] c\ninstaller exit rc=0\n'
app.setPalette(palette('#ffffff', '#000000'))
dlg = open_window()
dlg._append_log(TEXT)
window, view = popout(dlg)
check(dlg.log_view, '#ffffff'); check(view, '#ffffff')
# The user switches to dark while the window is open: lines that are
# there already change too.
app.setPalette(palette('#1e1e1e', '#e6e6e6'))
pump()
check(dlg.log_view, '#1e1e1e'); check(view, '#1e1e1e')
dlg._append_log(TEXT)
check(dlg.log_view, '#1e1e1e'); check(view, '#1e1e1e')
""", _LOG)
