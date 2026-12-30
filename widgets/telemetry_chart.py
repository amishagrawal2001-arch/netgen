"""The charts of the Values window: values over time, and when a neighbour was
up. What is drawn comes from utils.telemetry_series, as in the report."""
from __future__ import annotations

from typing import Any, List, Optional, Tuple

from PyQt5.QtCore import QPointF, QRectF, Qt
from PyQt5.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPainterPath, QPen
from PyQt5.QtWidgets import QFrame, QLabel, QScrollArea, QSizePolicy, QVBoxLayout, QWidget

from utils import telemetry_client as tc
from utils import telemetry_series as ts


class Drawn(QWidget):
    """One chart. The pointer shows the values of all lines at its moment."""

    def __init__(self, what: Any, history: ts.History):
        super().__init__()
        self.what, self.history = what, history
        self.drawing: Optional[ts.Drawing] = None
        self.pointer: Optional[float] = None
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._draw()

    def set(self, what: Any, history: ts.History) -> None:
        self.what, self.history = what, history
        self._draw()

    def _draw(self) -> None:
        h, width = self.history, max(260, self.width())
        self.drawing = ts.draw(self.what, h.start, h.end, h.step, width) if isinstance(
            self.what, ts.Chart) else ts.draw_strips(self.what, h.start, h.end, width)
        self.setAccessibleName(self.what.title if isinstance(self.what, ts.Chart) else "Neighbours")
        self.setFixedHeight(int(self.drawing.height))
        self.update()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if event.oldSize().width() != event.size().width():
            self._draw()

    def mouseMoveEvent(self, event) -> None:
        self.pointer = float(event.x())
        self.update()

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        self.pointer = None
        self.update()

    # ------------------------------------------------------------- to draw it

    def _colours(self) -> Tuple[Tuple[str, ...], QColor, QColor, QColor, QColor]:
        """(those of the lines, the ground, the text, quiet text, the grid)"""
        ground, text = self.palette().base().color(), self.palette().text().color()
        dark = ground.lightness() < 128
        quiet, grid = QColor(text), QColor(text)
        quiet.setAlpha(170)
        grid.setAlpha(45 if dark else 32)
        return (ts.DARK if dark else ts.LIGHT), ground, text, quiet, grid

    def _font(self, bold: bool = False, pixels: int = 12) -> QFont:
        font = QFont(self.font())
        font.setPixelSize(pixels)
        font.setBold(bold)
        return font

    def paintEvent(self, _event) -> None:
        lines, ground, text, quiet, grid = self._colours()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.fillRect(self.rect(), ground)
        for mark in self.drawing.marks:
            first, last = QPointF(*mark.at[0]), QPointF(*mark.at[-1])
            if mark.kind == "text":
                p.setFont(self._font(mark.look == "title", 14 if mark.look == "title" else 12))
                p.setPen(quiet if mark.look == "quiet" else text)
                wide = QFontMetricsF(p.font()).horizontalAdvance(mark.text)
                p.drawText(first - QPointF({"middle": wide / 2, "end": wide}.get(mark.side, 0), 0),
                           mark.text)
            elif mark.kind == "rule":
                p.setPen(QPen(grid, 1))
                p.drawLine(first, last)
            elif mark.kind == "key":
                p.setPen(QPen(QColor(lines[mark.look]), 2))
                p.drawLine(first, last)
            elif mark.kind == "line":
                way = QPainterPath(first)
                for spot in mark.at[1:]:
                    way.lineTo(*spot)
                p.setBrush(Qt.NoBrush)
                p.setPen(QPen(QColor(lines[mark.look]), 2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                p.drawPath(way)
            else:
                p.setPen(Qt.NoPen)
                if mark.kind == "dot":
                    p.setBrush(QColor(lines[mark.look]))
                    p.drawEllipse(first, 4, 4)
                else:
                    p.setBrush(QColor(ts.UP if mark.kind == "up" else ts.DOWN))
                    p.drawRoundedRect(QRectF(first, last), 2, 2)
        if self.pointer is not None:
            self._draw_pointer(p, lines, ground, text, quiet)
        p.end()

    def said_at(self, x: float) -> Tuple[Optional[float], List[Tuple[int, str, str]]]:
        """(the moment there, [(number of the line's colour or -1, value, name)])"""
        left, _top, right, _bottom = self.drawing.plot
        if right <= left or not left - 6 <= x <= right + 6:
            return None, []
        h = self.history
        at = h.start + (x - left) / (right - left) * (h.end - h.start)
        if isinstance(self.what, ts.Chart):
            then, values = ts.near(self.what, at, h.step)
            unit = self.what.unit if self.what.unit not in ("bit/s", "B", "a second") else ""
            return then, [(n, f"{ts.rate_text(v, self.what.unit)} {unit}".strip(), line.name)
                          for n, line, v in zip(ts.colours(self.what), self.what.lines, values)
                          if v is not None]
        at = min(max(at, h.start), h.end)
        return at, [(-1, "Up" if up else "Down", strip.name) for strip in self.what
                    for begin, end, up in strip.parts if begin <= at <= end]

    def _draw_pointer(self, p, lines, ground, text, quiet) -> None:
        at, said = self.said_at(self.pointer)
        if at is None or not said:
            return
        x = self.drawing.x_of(at)
        _left, top, _right, bottom = self.drawing.plot
        p.setPen(QPen(quiet, 1))
        p.drawLine(QPointF(x, top), QPointF(x, bottom))
        strong, plain = self._font(True), self._font()
        bold, thin = QFontMetricsF(strong), QFontMetricsF(plain)
        head = tc.clock(at, self.history.end - self.history.start)
        row = thin.height() + 3
        values = max(bold.horizontalAdvance(value) for _n, value, _name in said)
        wide = max(thin.horizontalAdvance(head), 20 + values + 8 + max(
            thin.horizontalAdvance(name) for _n, _v, name in said)) + 20
        high = row * (len(said) + 1) + 12
        box = QRectF(x + 12 if x + 12 + wide < self.width() else max(2, x - 12 - wide),
                     max(0, min(top, self.height() - high - 1)), wide, high)
        p.setPen(QPen(quiet, 1))
        p.setBrush(ground)
        p.drawRoundedRect(box, 6, 6)
        y = box.top() + 6 + thin.ascent()
        p.setPen(quiet)
        p.setFont(plain)
        p.drawText(QPointF(box.left() + 10, y), head)
        for number, value, name in said:
            y += row
            if number >= 0:
                p.setPen(QPen(QColor(lines[number]), 2))
                p.drawLine(QPointF(box.left() + 10, y - 4), QPointF(box.left() + 24, y - 4))
            else:
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(ts.UP if value == "Up" else ts.DOWN))
                p.drawRoundedRect(QRectF(box.left() + 10, y - 9, 10, 10), 2, 2)
            p.setPen(text)
            p.setFont(strong)
            p.drawText(QPointF(box.left() + 30, y), value)
            p.setPen(quiet)
            p.setFont(plain)
            p.drawText(QPointF(box.left() + 30 + values + 8, y), name)


class Charts(QScrollArea):
    """The charts below each other"""

    def __init__(self):
        super().__init__()
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.StyledPanel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body = QWidget()
        body.setObjectName("charts")
        body.setStyleSheet("#charts { background: palette(base); }")
        self._layout = QVBoxLayout(body)
        self._layout.setContentsMargins(14, 12, 14, 12)
        self._layout.setSpacing(16)
        self.message = QLabel()
        self.message.setAlignment(Qt.AlignCenter)
        self.message.setWordWrap(True)
        self._layout.addWidget(self.message, 1)
        self._layout.addStretch(1)
        self.setWidget(body)
        self.drawn: List[Drawn] = []

    def show_all(self, what: List[Any], history: Optional[ts.History], message: str = "") -> None:
        """New values for the same charts keep their place and the pointer.
        `message`: what is said when there are none."""
        self.message.setText(message)
        self.message.setVisible(not what)
        while len(self.drawn) > len(what):
            old = self.drawn.pop()
            self._layout.removeWidget(old)
            old.deleteLater()
        for number, one in enumerate(what):
            if number < len(self.drawn):
                self.drawn[number].set(one, history)
            else:
                new = Drawn(one, history)
                self.drawn.append(new)
                self._layout.insertWidget(number, new)
                new.show()
        # Room for all of them now, not in the next round of events: until then
        # they would be painted over each other.
        body = self.widget()
        body.resize(body.width(), max(self.viewport().height(),
                                      self._layout.minimumSize().height()))
