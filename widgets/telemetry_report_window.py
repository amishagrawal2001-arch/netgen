"""The report of a test: what was sent, what went into and out of each switch
on the way, what was received, and where packets are missing."""
from __future__ import annotations

import html
import os
import time
from typing import Any, Dict, List, Optional

from PyQt5 import sip
from PyQt5.QtCore import QPointF, QRectF, Qt, QTimer
from PyQt5.QtGui import QColor, QFont, QFontMetrics, QPainter, QPalette, QPen, QPolygonF
from PyQt5.QtWidgets import (
    QApplication, QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QMessageBox, QPushButton,
    QSizePolicy, QVBoxLayout, QWidget)

from utils import telemetry_client as tc
from utils.devices_tab_background import in_background, side_by_side
from widgets.dpdk_cards import color
from widgets.l2_emulation_tab import StatusLine
from widgets.scroll_body import in_scroll_area

VERDICT = {"ok": ("#f0fdf4", "#bbf7d0", "#166534"), "warn": ("#fffbeb", "#fde68a", "#92400e"),
           "bad": ("#fef2f2", "#fecaca", "#b91c1c"), "": ("#f8fafc", "#cbd5e1", "#334155")}


class WayView(QWidget):
    """The counts as boxes from the sender to the receiver, as many beside
    each other as fit."""
    WIDTH, HEIGHT, GAP, BELOW = 178, 78, 34, 54

    def __init__(self):
        super().__init__()
        self.steps: List[Dict[str, Any]] = []
        policy = QSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        self.setMinimumWidth(self.WIDTH + 4)

    def set_steps(self, steps: List[Dict[str, Any]]) -> None:
        self.steps = steps
        self.setAccessibleName("; ".join(
            f"{s['name']}: {tc.count_text(s['count'])}" for s in steps))
        self.updateGeometry()
        self.setFixedHeight(self.heightForWidth(self.width()))
        self.update()

    def _in_a_line(self, width: int) -> int:
        return max(1, (width + self.GAP - 4) // (self.WIDTH + self.GAP))

    @staticmethod
    def _below(step: Dict[str, Any]) -> str:
        """The text under its box"""
        return f"{step['fewer']:,.0f} fewer: {step.get('why') or ''}" if step.get("fewer") else \
            "with other traffic" if step.get("other") else \
            "not complete" if step.get("short") else ""

    def _tops(self, width: int) -> List[int]:
        """Where each line of boxes begins, and at last where all ends: there
        is only room below the boxes where something is said."""
        one, tops = self._in_a_line(width), [2]
        for start in range(0, max(1, len(self.steps)), one):
            tops.append(tops[-1] + self.HEIGHT + (
                self.BELOW if any(map(self._below, self.steps[start:start + one])) else 16))
        return tops

    def heightForWidth(self, width: int) -> int:
        return self._tops(width)[-1]

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        wanted = self.heightForWidth(self.width())
        if self.height() != wanted:
            self.setFixedHeight(wanted)

    def _place(self, number: int) -> QRectF:
        row, column = divmod(number, self._in_a_line(self.width()))
        return QRectF(2 + column * (self.WIDTH + self.GAP), self._tops(self.width())[row],
                      self.WIDTH, self.HEIGHT)

    def paintEvent(self, _event) -> None:
        paint = QPainter(self)
        paint.setRenderHint(QPainter.Antialiasing)
        text = self.palette().color(QPalette.WindowText)
        soft, bad = QColor(color("note", self)), QColor(color("bad", self))
        dark = self.palette().color(QPalette.Window).lightness() < 128
        small, big = QFont(self.font()), QFont(self.font())
        small.setPixelSize(12)
        big.setPixelSize(18)
        big.setBold(True)
        for number, step in enumerate(self.steps):
            box = self._place(number)
            lost = bool(step.get("fewer"))
            paint.setPen(QPen(bad if lost else QColor("#94a3b8"), 1.4,
                              Qt.DashLine if step["count"] is None else Qt.SolidLine))
            paint.setBrush(QColor("#3f1d1d" if dark else "#fef2f2") if lost else
                           QColor("#1e293b" if dark else "#ffffff"))
            paint.drawRoundedRect(box, 7, 7)
            inside = box.adjusted(10, 8, -10, -8)
            for font, ink, what, align in (
                    (small, soft, step["name"], Qt.AlignTop),
                    (small, soft, step.get("port") or "", Qt.AlignBottom),
                    (big if step["count"] is not None else small, text,
                     tc.count_text(step["count"]), Qt.AlignVCenter)):
                paint.setFont(font)
                paint.setPen(ink)
                paint.drawText(inside, int(align | Qt.AlignLeft), QFontMetrics(font).elidedText(
                    what, Qt.ElideMiddle, int(inside.width())))
            below = QRectF(box.left(), box.bottom() + 3, box.width() + self.GAP - 6, self.BELOW - 6)
            said = self._below(step)
            if said:
                paint.setFont(small)
                paint.setPen(bad if lost else soft)
                paint.drawText(below, int(Qt.AlignTop | Qt.AlignLeft | Qt.TextWordWrap), said)
            if number + 1 < len(self.steps) and (number + 1) % self._in_a_line(self.width()):
                gone = bool(self.steps[number + 1].get("fewer"))
                self._arrow(paint, box.right() + 5, box.center().y(), self.GAP - 10,
                            bad if gone else QColor(color("busy", self)))
        paint.end()

    @staticmethod
    def _arrow(paint, x, y, length, ink) -> None:
        paint.setPen(QPen(ink, 2))
        paint.drawLine(QPointF(x, y), QPointF(x + length - 5, y))
        paint.setBrush(ink)
        paint.setPen(Qt.NoPen)
        paint.drawPolygon(QPolygonF([QPointF(x + length - 7, y - 5), QPointF(x + length, y),
                                     QPointF(x + length - 7, y + 5)]))


class TestWindow(QDialog):
    """Chooses a test of the last 24 hours, and shows what the collector says
    of it. `tab`: the Telemetry tab, which knows the collector. `stream`: the
    id of a stream to begin with, else the newest test."""
    TITLE, WIDE, HIGH = "", 920, 500
    COPIED = "Copied."

    def __init__(self, window, tab, stream: str = ""):
        super().__init__(window)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle(self.TITLE)
        self._tab, self._stream = tab, stream
        self._answers: Dict[str, Any] = {}
        self._tests: List[tc.Test] = []
        self._shown: Optional[Dict[str, Any]] = None
        self._asking = False
        self._turn = 0

        self.test_box = tests_box()
        self.test_box.activated.connect(lambda _index: self._ask_collector())
        self.again = self._button("Refresh", self.look, "Look for new tests, and count again.")
        self.copy_button = self._button("Copy", self.copy, "All of it as text")
        self.save_button = self._button("Save…", self.save)
        top = QHBoxLayout()
        top.addWidget(QLabel("Test:"))
        top.addWidget(self.test_box, 1)
        for one in (self.again, self.copy_button, self.save_button):
            top.addWidget(one)

        self.verdict = QLabel()
        self.verdict.setWordWrap(True)
        self.verdict.setTextFormat(Qt.PlainText)
        self.verdict.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.facts = QLabel()
        self.facts.setWordWrap(True)
        self.facts.setTextInteractionFlags(Qt.TextSelectableByMouse)
        body = QWidget()
        page = QVBoxLayout(body)
        page.setContentsMargins(0, 6, 0, 0)
        page.setSpacing(12)
        page.addWidget(self.verdict)
        self._fill(page)
        page.addWidget(self.facts)
        page.addStretch(1)
        self.status = StatusLine()
        close = self._button("Close", self.reject)
        self.bottom = QHBoxLayout()
        self.bottom.addWidget(self.status, 1)
        self.bottom.addWidget(close)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.addLayout(top)
        layout.addWidget(in_scroll_area(body), 1)
        layout.addLayout(self.bottom)
        screen = window.screen().availableGeometry()
        self.resize(min(self.WIDE, screen.width() - 40), min(self.HIGH, screen.height() - 80))
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.look)
        self._say_only("Looks for tests…")
        self.look()

    # What is different in each window

    def _fill(self, page: QVBoxLayout) -> None:
        """What is between the verdict and the facts"""
        raise NotImplementedError

    def _ask_also(self) -> Any:
        """Beside the tests of the servers. In a thread."""

    def _looked_also(self, answer: Any) -> List[str]:
        """More entries for the list, after the tests"""
        return []

    def _first(self) -> int:
        """The test to begin with"""
        return 0

    def _question(self, test: tc.Test, body: Dict[str, Any]) -> tuple:
        """(server, path, body) of what is asked about a test"""
        raise NotImplementedError

    def _why(self, answer: tc.Answer) -> str:
        return tc.sentence(answer.error) if answer.error else ""

    def _show(self, said: Dict[str, Any]) -> None:
        raise NotImplementedError

    def _hide(self) -> None:
        """There is only a sentence to show."""

    def _text(self) -> str:
        raise NotImplementedError

    def _file(self, made: str) -> tuple:
        """(its name, what is in it)"""
        raise NotImplementedError

    @staticmethod
    def _button(name, what, tip="") -> QPushButton:
        button = QPushButton(name)
        button.setToolTip(tip)
        button.setAutoDefault(False)
        button.clicked.connect(lambda _checked=False: what())
        return button

    # ------------------------------------------------------------ to find tests

    def look(self) -> None:
        """Ask all servers what they sent in the last 24 hours."""
        if self._asking:
            return
        self._asking = True
        self._timer.stop()
        servers = self._tab._online()

        def one(server):
            if server is None:
                return self._ask_also()
            said = tc.ask(server, "/api/telemetry/tests", seconds=15)
            return time.monotonic(), said
        in_background(self, lambda: side_by_side(one, [None, *servers]),
                      lambda answers, error: self._looked(servers, answers or [None], error))

    def _looked(self, servers, answers, error) -> None:
        self._asking = False
        known, faults = {}, []
        names = self._tab.names()
        for server, (at, said) in zip(servers, answers[1:]):
            if said.error:
                faults.append(f"{names.get(server, server)} "
                              + (tc.OLDER if said.older else f"did not answer: {said.error}"))
            else:
                known[server] = (at, said.data)
        self._answers = known
        chosen, place = self.chosen(), self.test_box.currentIndex() - len(self._tests)
        self._tests = tc.tests_of(known)
        more = self._looked_also(answers[0])
        keep = self._place_of(chosen) if chosen or not 0 <= place < len(more) else \
            len(self._tests) + place
        self.test_box.clear()
        for test in self._tests:
            self.test_box.addItem(f"{tc.test_title(test)}, {tc.ended_text(test)}")
        self.test_box.addItems(more)
        self.status.setText(" · ".join(faults) if faults else "" if error is None else str(error))
        if not self.test_box.count():
            self._say_only("No test in the last 24 hours." if known else
                           "No server that is online can tell about its tests." if servers else
                           "No server is online.")
            self._timer.start(10000)    # one can begin while the window is open
            return
        self.test_box.setCurrentIndex(keep)
        self._ask_collector()

    def chosen(self) -> Optional[tc.Test]:
        index = self.test_box.currentIndex()
        return self._tests[index] if 0 <= index < len(self._tests) else None

    def _place_of(self, before: Optional[tc.Test]) -> int:
        """The same test in the new list, else the stream asked for, else the
        first one of this window"""
        ids = {s.get("id") for s in before.streams} if before else {self._stream}
        for number, test in enumerate(self._tests):
            if ids & {s.get("id") for s in test.streams} and (
                    not before or before.server == test.server):
                return number
        return self._first()

    def _ask_collector(self) -> None:
        test = self.chosen()
        if test is None:
            return
        self._turn += 1
        turn = self._turn
        body = tc.report_body(test, self._answers, self._tab.names(), self._tests)
        server, path, body = self._question(test, body)
        in_background(self, lambda: tc.ask(server, path, body, seconds=30),
                      lambda answer, error: self._answered(turn, test, body, answer, error))

    def _answered(self, turn, test, body, answer, error) -> None:
        if turn != self._turn or sip.isdeleted(self):
            return
        why = str(error) if error else self._why(answer)
        if why:
            self._say_only(why, "bad")
            return
        said = answer.data
        if said.get("state") == "waiting":
            self._say_only(f"{said.get('text') or 'Waits for the last counts.'} "
                           f"That takes {said.get('seconds', 5)} s more.")
            self._timer.start(1000 * min(10, max(1, int(said.get("seconds") or 5))))
            return
        self._shown = {"report": said, "body": body, "test": test, "title": tc.test_title(test),
                       "when": self._when(test)}
        self._show(said)
        self._show_buttons()
        if said.get("runs"):
            self._timer.start(5000)

    @staticmethod
    def _when(test: tc.Test) -> str:
        """By the clock of this computer"""
        ago = time.time() - time.monotonic()
        began = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(test.began_at + ago))
        if test.ends_at is None:
            return f"Began {began}, still running"
        return f"From {began} to " + time.strftime("%H:%M:%S", time.localtime(test.ends_at + ago))

    def _paint_verdict(self, text: str, level: str) -> None:
        back, line, ink = VERDICT.get(level, VERDICT[""])
        self.verdict.setStyleSheet(
            f"background: {back}; border: 1px solid {line}; color: {ink}; border-radius: 7px; "
            f"padding: 10px 14px; font-size: 15px; font-weight: {'600' if level else '400'};")
        self.verdict.setText(text)

    def _say_only(self, text: str, level: str = "") -> None:
        self._shown = None
        self._paint_verdict(text, level)
        self._hide()
        self.facts.clear()
        self._show_buttons()

    def _show_buttons(self) -> None:
        self.copy_button.setEnabled(bool(self._shown))
        self.save_button.setEnabled(bool(self._shown))

    # --------------------------------------------------------- to take it along

    def copy(self) -> None:
        if self._shown:
            QApplication.clipboard().setText(self._text())
            self.status.setText(self.COPIED)

    def save(self) -> None:
        if not self._shown:
            return
        name, text = self._file(f"Made by netgen, {time.strftime('%Y-%m-%d %H:%M')}")
        path, _kind = QFileDialog.getSaveFileName(
            self, "Save", os.path.join(os.path.expanduser("~/Downloads"), name), "Web page (*.html)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        except OSError as exc:
            QMessageBox.warning(self, self.TITLE, f"It could not be saved: {exc.strerror or exc}")
            return
        self.status.setText(f"Saved: {path}")


def tests_box() -> QComboBox:
    box = QComboBox()
    box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    box.setMinimumContentsLength(30)
    # The list of macOS would show all tests, as wide as the longest name.
    box.setStyleSheet("QComboBox { combobox-popup: 0; }")
    box.setMaxVisibleItems(16)
    return box


class ReportWindow(TestWindow):
    TITLE = "Test Report"
    COPIED = "The report is copied."

    def _fill(self, page) -> None:
        self.save_button.setText("Save Report…")
        self.save_button.setToolTip("One file with the counts, the times and the settings of the "
                                    "streams.")
        self.way = WayView()
        page.addWidget(self.way)

    def _question(self, test, body) -> tuple:
        # Without a collector the sending server tells what it knows itself.
        return self._tab.collector() or test.server, "/api/telemetry/report", body

    def _hide(self) -> None:
        self.way.hide()

    def _show(self, said: Dict[str, Any]) -> None:
        self._paint_verdict(said.get("verdict") or "", said.get("level") or "")
        self.way.show()
        self.way.set_steps(said.get("steps") or [])
        lines = [f"<b>{html.escape(self._shown['when'])}</b>"]
        for fact in said.get("facts") or ():
            text = html.escape(str(fact["text"]))
            if fact.get("level") in ("bad", "warn"):
                text = f"<span style='color:{color(fact['level'], self)}'>{text}</span>"
            lines.append(f"<b>{html.escape(str(fact['name']))}:</b> {text}")
        lines += [f"<span style='color:{color('note', self)}'>{html.escape(str(note))}</span>"
                  for note in said.get("notes") or ()]
        self.facts.setText("<br>".join(lines))

    def _text(self) -> str:
        return tc.report_text(self._shown["title"], self._shown["when"], self._shown["report"])

    def _file(self, made: str) -> tuple:
        shown = self._shown
        return tc.file_name(shown["test"]), tc.report_file(
            shown["title"], shown["when"], shown["report"], shown["body"], shown["test"].streams, made)
