"""The install log: a text view that follows new lines only while the user
is at the bottom, and the separate window that shows the same log.
"""
from __future__ import annotations

from PyQt5.QtCore import QEvent, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import (
    QColor, QFont, QKeySequence, QPalette, QResizeEvent, QTextBlockFormat,
    QTextCharFormat, QTextCursor,
)
from PyQt5.QtWidgets import (
    QHBoxLayout, QPlainTextEdit, QPushButton, QShortcut, QVBoxLayout, QWidget,
)

from utils.install_log import ERROR, NORMAL, SUCCESS, WARNING

# level: (on a light background, on a dark one). All readable: at least 4.5:1.
LEVEL_COLORS = {
    ERROR: ("#b91c1c", "#f87171"),
    WARNING: ("#a16207", "#fbbf24"),
    SUCCESS: ("#15803d", "#4ade80"),
}
# Each text block remembers its level as a number, so that the colours can
# follow a switch between light and dark, and the other window can copy them.
_STATES = (NORMAL, ERROR, WARNING, SUCCESS)

# macOS hides scroll bars until you scroll. A styled one stays visible.
# Only the bar has a style sheet: a text view with one would keep its old
# colours when the user switches between light and dark.
_BAR_STYLE = (
    "QScrollBar:vertical{background:palette(alternate-base); width:13px; margin:0;}"
    "QScrollBar::handle:vertical{background:#8b95a5; border-radius:4px; margin:2px;"
    " min-height:28px;}"
    "QScrollBar::handle:vertical:hover{background:#64748b;}"
    "QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{height:0;}"
)


class InstallLogView(QPlainTextEdit):
    """Read-only log. New lines never move the user's place, cursor or
    selection; the view goes along with them only while it shows the end."""

    MAX_LINES = 5000

    lines_added = pyqtSignal(list)  # [(text, level), ...]
    cleared = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setReadOnly(True)
        self.setUndoRedoEnabled(False)
        self.setMaximumBlockCount(self.MAX_LINES)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        self.verticalScrollBar().setStyleSheet(_BAR_STYLE)
        font = QFont()
        font.setFamilies(["Menlo", "Consolas", "DejaVu Sans Mono", "monospace"])
        font.setStyleHint(QFont.Monospace)
        font.setPixelSize(11)
        self.setFont(font)
        self._empty = True
        self._follow = True
        self._pressed = False   # mouse button down: maybe selecting
        self._own_move = 0      # > 0 while the view itself scrolls
        self._dark = self._is_dark()

        self._jump = QPushButton("Jump to newest ↓", self)
        self._jump.setCursor(Qt.PointingHandCursor)
        self._jump.setFocusPolicy(Qt.NoFocus)
        self._jump.setStyleSheet(
            "QPushButton{background:#1d4ed8; color:white; border:none;"
            " border-radius:9px; padding:4px 12px; font-size:11px;}"
            "QPushButton:hover{background:#1e40af;}")
        self._jump.hide()
        self._jump.clicked.connect(self.jump_to_newest)

        bar = self.verticalScrollBar()
        bar.valueChanged.connect(self._on_scrolled)
        bar.rangeChanged.connect(self._on_range)
        self.selectionChanged.connect(self._on_selection)

    # -- what the rest of the window uses ----------------------------------

    def is_following(self) -> bool:
        return self._follow and not self._pressed

    def add_lines(self, lines: list) -> None:
        """Add (text, level) pairs at the end."""
        if not lines:
            return
        bar, side = self.verticalScrollBar(), self.horizontalScrollBar()
        follow, value, side_value = self.is_following(), bar.value(), side.value()
        top = self.firstVisibleBlock()
        top_number, offset = top.blockNumber(), value - top.firstLineNumber()
        before = self.blockCount()
        self._own_move += 1
        try:
            added = self._insert(lines)
            if follow:
                self._to_bottom()
            else:
                # The oldest lines may have gone (MAX_LINES). Stay with the
                # line the user is reading, not with its number.
                gone = before + added - self.blockCount()
                block = self.document().findBlockByNumber(max(0, top_number - gone))
                bar.setValue(block.firstLineNumber() + (offset if top_number >= gone else 0))
            side.setValue(side_value)
        finally:
            self._own_move -= 1
        self._show_jump()
        self.lines_added.emit(lines)

    def lines(self) -> list:
        """All (text, level) pairs shown."""
        out = []
        block = self.document().firstBlock()
        while block.isValid() and not self._empty:
            out.append((block.text(), _STATES[max(0, block.userState())]))
            block = block.next()
        return out

    def clear(self) -> None:
        self._own_move += 1
        try:
            super().clear()
        finally:
            self._own_move -= 1
        self._empty = True
        self._follow = True
        self._show_jump()
        self.cleared.emit()

    def jump_to_newest(self) -> None:
        self._follow = True
        self._to_bottom()
        self._show_jump()

    # -- adding text --------------------------------------------------------

    def _insert(self, lines: list) -> int:
        """Through a cursor of its own: appendPlainText() would scroll.
        Returns the number of blocks added."""
        cursor = QTextCursor(self.document())
        cursor.movePosition(QTextCursor.End)
        users, end, added = self.textCursor(), cursor.position(), 0
        anchor, position = users.anchor(), users.position()
        cursor.beginEditBlock()
        for text, level in lines:
            if self._empty:
                self._empty = False
            else:
                cursor.insertBlock(QTextBlockFormat(), QTextCharFormat())
                added += 1
            cursor.block().setUserState(_STATES.index(level))
            cursor.insertText(text, self._format(level))
        new_end = cursor.position()
        cursor.endEditBlock()  # drops the oldest lines beyond MAX_LINES
        if end in (anchor, position):
            # Qt moves a cursor at the very end along with the new text.
            dropped = new_end - (self.document().characterCount() - 1)
            users = self.textCursor()
            users.setPosition(max(0, anchor - dropped))
            users.setPosition(max(0, position - dropped), QTextCursor.KeepAnchor)
            self.setTextCursor(users)
        return added

    def _format(self, level: str) -> QTextCharFormat:
        fmt = QTextCharFormat()
        if level in LEVEL_COLORS:
            fmt.setForeground(QColor(LEVEL_COLORS[level][self._dark]))
        return fmt  # without a colour the view's own text colour applies

    def _is_dark(self) -> bool:
        return self.palette().color(QPalette.Base).lightness() < 128

    def _recolor(self) -> None:
        self._dark = self._is_dark()
        self._own_move += 1
        value = self.verticalScrollBar().value()
        try:
            cursor = QTextCursor(self.document())
            cursor.beginEditBlock()
            block = self.document().firstBlock()
            while block.isValid():
                level = _STATES[max(0, block.userState())]
                if level != NORMAL:
                    cursor.setPosition(block.position())
                    cursor.movePosition(QTextCursor.EndOfBlock, QTextCursor.KeepAnchor)
                    cursor.setCharFormat(self._format(level))
                block = block.next()
            cursor.endEditBlock()
            self.verticalScrollBar().setValue(value)
        finally:
            self._own_move -= 1

    # -- following ----------------------------------------------------------

    def _to_bottom(self) -> None:
        bar = self.verticalScrollBar()
        self._own_move += 1
        try:
            # Wrapped lines are measured when they come into view, which can
            # move the end once more.
            for _ in range(5):
                if bar.value() >= bar.maximum():
                    break
                bar.setValue(bar.maximum())
        finally:
            self._own_move -= 1

    def _on_scrolled(self, value: int) -> None:
        if not self._own_move:
            self._follow = value >= self.verticalScrollBar().maximum()
            self._show_jump()

    def _on_range(self, *_args) -> None:
        if not self._own_move:
            if self.is_following():
                self._to_bottom()
            self._show_jump()

    def _on_selection(self) -> None:
        # Text that is being selected must not run away.
        if not self._own_move and self.textCursor().hasSelection():
            self._follow = False
            self._show_jump()

    def _show_jump(self) -> None:
        bar = self.verticalScrollBar()
        away = not self._follow and bar.value() < bar.maximum()
        if away != (not self._jump.isHidden()):
            self._jump.setVisible(away)
        if away:
            self._place_jump()

    def _place_jump(self) -> None:
        size, view = self._jump.sizeHint(), self.viewport().geometry()
        self._jump.setGeometry(view.right() - size.width() - 10,
                               view.bottom() - size.height() - 8,
                               size.width(), size.height())
        self._jump.raise_()

    # -- Qt events ----------------------------------------------------------

    def mousePressEvent(self, e):  # noqa: N802 - Qt override
        self._pressed = e.button() == Qt.LeftButton
        super().mousePressEvent(e)

    def mouseReleaseEvent(self, e):  # noqa: N802 - Qt override
        super().mouseReleaseEvent(e)
        self._pressed = False
        if self.textCursor().hasSelection():
            self._follow = False
        # A plain click at the end changes nothing: catch up with the lines
        # that came while the button was down.
        if self._follow:
            self._to_bottom()
        self._show_jump()

    def resizeEvent(self, e):  # noqa: N802 - Qt override
        self._own_move += 1
        try:
            super().resizeEvent(e)
        finally:
            self._own_move -= 1
        if self._follow:
            self._to_bottom()
        self._show_jump()

    def showEvent(self, e):  # noqa: N802 - Qt override
        super().showEvent(e)
        self._pressed = False
        # Lines that came while it was hidden are only measured from now on.
        self._catch_up()
        QTimer.singleShot(0, self._catch_up)  # and with its final size

    def _catch_up(self) -> None:
        # While hidden, Qt lets the scroll range end with the last line at
        # the top of the view, and showing it does not correct that. A
        # resize does.
        size = self.viewport().size()
        self.resizeEvent(QResizeEvent(size, size))

    def changeEvent(self, e):  # noqa: N802 - Qt override
        super().changeEvent(e)
        if (e.type() in (QEvent.PaletteChange, QEvent.StyleChange)
                and hasattr(self, "_dark") and self._is_dark() != self._dark):
            self._recolor()


class InstallLogWindow(QWidget):
    """The same log in a window of its own. It has no parent, so it stays
    above nothing and other windows can come in front of it."""

    def __init__(self, source: InstallLogView, title: str = "Install log"):
        super().__init__(None, Qt.Window)
        self.setAttribute(Qt.WA_QuitOnClose, False)
        self.setWindowTitle(title)
        self.resize(1100, 720)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        # A text of its own, not the other view's: two views on one text
        # share its line layout, and only one of them scrolls.
        self.view = InstallLogView(self)
        self.view.add_lines(source.lines())
        source.lines_added.connect(self.view.add_lines)
        source.cleared.connect(self.view.clear)
        source.destroyed.connect(self.close)
        layout.addWidget(self.view, 1)
        row = QHBoxLayout()
        row.addStretch(1)
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        row.addWidget(close)
        layout.addLayout(row)
        for keys in (QKeySequence(Qt.Key_Escape), QKeySequence(QKeySequence.Close)):
            QShortcut(keys, self).activated.connect(self.close)
