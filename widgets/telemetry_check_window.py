"""Is the telemetry of a switch right? What netgen did, what the switch reported
of it, and the result of the last check next to it. And how fast it reports a
change."""
from __future__ import annotations

import html
import re
import time
from typing import Any, Dict, List, Optional

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDoubleSpinBox, QHBoxLayout, QHeaderView,
    QLabel, QProgressBar, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from utils import telemetry_check_client as cc
from utils import telemetry_client as tc
from utils.devices_tab_background import in_background, side_by_side
from utils.wide_form import WideForm
from widgets.dpdk_cards import color
from widgets.telemetry_report_window import TestWindow, tests_box


class WholeTable(QTableWidget):
    """As high as its rows: the page around it scrolls."""

    def __init__(self):
        super().__init__(0, 0)
        self._head: List[str] = []      # only while it is filled
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.verticalHeader().hide()
        self.setWordWrap(True)
        self.setAlternatingRowColors(True)
        self.horizontalHeader().setHighlightSections(False)
        self.horizontalHeader().setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)

    def fill(self, head: List[str], lines: List[tuple]) -> None:
        self._head = []
        self.clear()
        self.setColumnCount(len(head))
        self.setHorizontalHeaderLabels(head)
        self.setRowCount(len(lines))
        for number, (tip, cells) in enumerate(lines):
            for column, (text, ink) in enumerate(cells):
                # A time is not broken in the middle.
                item = QTableWidgetItem(re.sub(r"(\d) (?=(min|s|h|ms)\b)", "\\1\u00a0", text))
                item.setToolTip(tip)
                if ink:
                    item.setForeground(QColor(ink))
                self.setItem(number, column, item)
        header = self.horizontalHeader()
        for column in range(len(head)):
            header.setSectionResizeMode(column, QHeaderView.Stretch if column in (1, 2)
                                        else QHeaderView.Interactive)
        self._head = head
        self._fit()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit()

    def _fit(self) -> None:
        if not self._head:
            return
        self.setColumnWidth(0, self.sizeHintForColumn(0) + 10)
        for column in range(3, self.columnCount()):     # long ones get a second line
            self.setColumnWidth(column, min(max(90, self.sizeHintForColumn(column) + 10),
                                            self.viewport().width() // 5))
        for column, name in enumerate(self._head):      # in two lines when it is narrow
            if self.fontMetrics().horizontalAdvance(name) + 14 > self.columnWidth(column):
                half = name.find(" ", len(name) // 2 - 2)
                name = name if half < 0 else f"{name[:half]}\n{name[half + 1:]}"
            self.horizontalHeaderItem(column).setText(name)
        self.resizeRowsToContents()
        for row in range(self.rowCount()):
            self.setRowHeight(row, self.rowHeight(row) + 8)
        high = self.horizontalHeader().sizeHint().height() + 2 * self.frameWidth() + sum(
            self.rowHeight(row) for row in range(self.rowCount()))
        if high != self.height():
            self.setFixedHeight(high)


class CheckWindow(TestWindow):
    """`switch`: how the collector tells of it"""
    WIDE, HIGH = 1060, 560

    def __init__(self, window, tab, switch: Dict[str, Any], stream: str = ""):
        self.switch = switch
        self.TITLE = f"Telemetry Check: {switch['name']}"
        self._kept: List[Dict[str, Any]] = []       # results of before, the newest first
        self._offset = 0.0                          # the clock of the collector minus monotonic()
        self._older: List[Dict[str, Any]] = []      # those of them that are in the list
        self._than: Any = None                      # what the user compares with
        super().__init__(window, tab, stream)
        self.speed_button = self._button(
            "Test Speed…", self.test_speed, "How fast the switch reports that a BGP neighbour went "
            "down. netgen takes one of its own down for some seconds.")
        self.bottom.insertWidget(1, self.speed_button)

    def _fill(self, page) -> None:
        self.copy_button.setToolTip("The result as text")
        self.save_button.setToolTip("The result as one file")
        self.table = WholeTable()
        page.addWidget(self.table)
        self.compare = QWidget()
        line = QHBoxLayout(self.compare)
        line.setContentsMargins(0, 0, 0, 0)
        line.addWidget(QLabel("Last time:"))
        self.compare_box = tests_box()
        self.compare_box.setToolTip("An earlier result of this switch, to see what a new software "
                                    "has changed.")
        self.compare_box.activated.connect(self._compare_with)
        line.addWidget(self.compare_box, 1)
        page.addWidget(self.compare)

    def _hide(self) -> None:
        self.table.hide()
        self.compare.hide()

    def test_speed(self) -> None:
        SpeedWindow(self).show()

    def done(self, result: int) -> None:
        for one in self.findChildren(SpeedWindow):      # a test ends with its window
            one.reject()
        super().done(result)

    # ------------------------------------------------------ tests and results

    def _ask_also(self) -> Any:
        before = time.monotonic()
        return before, tc.ask(self._tab.collector(), cc.check_path(self.switch["id"]))

    def _looked_also(self, answer: Any) -> List[str]:
        if answer and not answer[1].error:
            at, said = answer[0], answer[1].data
            self._kept, self._offset = said.get("results") or [], said.get("now", 0) - at
        self._older = [k for k in self._kept if not any(self._is_of(k, t) for t in self._tests)]
        return [f"Result of {cc.kept_title(k)}" for k in self._older]

    def _is_of(self, kept: Dict[str, Any], test: Optional[tc.Test]) -> bool:
        return bool(test and test.ends_at is not None and kept.get("test") == tc.test_title(test)
                    and abs(kept["ended"] - self._offset - test.ends_at) < 2 * cc.SAME_TEST)

    def _first(self) -> int:
        return cc.newest_at(self.switch, self._tests, self._answers)

    def _question(self, test, body) -> tuple:
        body = {**body, "title": tc.test_title(test),
                "about": cc.about_of(self.switch, self._answers)}
        return self._tab.collector(), cc.check_path(self.switch["id"]), body

    def _why(self, answer) -> str:
        return cc.reason(answer)

    def _ask_collector(self) -> None:
        place = self.test_box.currentIndex() - len(self._tests)
        if 0 <= place < len(self._older):
            kept = self._older[place]
            self._turn += 1         # an answer that still comes is not for this one
            self._shown = {"report": kept, "test": None, "title": kept.get("test") or "",
                           "when": f"Ended {cc.date_text(kept['ended'])}", "kept": kept}
            self._show(kept)
            self._show_buttons()
            return
        super()._ask_collector()

    # --------------------------------------------------------------- the result

    def _others(self) -> List[Dict[str, Any]]:
        """What the one that is shown can be compared with"""
        shown = self._shown
        return [k for k in self._kept if k is not shown.get("kept")
                and not self._is_of(k, shown["test"])]

    def _before(self) -> Optional[Dict[str, Any]]:
        others = self._others()
        if self._than == "":
            return None
        mine = next((k for k in others if k["ended"] == self._than), None)
        if mine:
            return mine
        kept, test = self._shown.get("kept"), self._shown["test"]
        ended = kept["ended"] if kept else float("inf") if test.ends_at is None else \
            test.ends_at + self._offset
        return next((k for k in others if k["ended"] < ended), None)

    def _compare_with(self, index: int) -> None:
        self._than = self.compare_box.itemData(index)
        if self._shown:
            self._show(self._shown["report"])

    def _show(self, said: Dict[str, Any]) -> None:
        self._paint_verdict(said.get("text") or "", said.get("level") or "")
        before, others = self._before(), self._others()
        head, lines = cc.table_of(said, before)
        old = {r["key"]: r for r in (before or {}).get("rows") or ()}

        def ink(row):
            return color(row["level"], self) if row and row["level"] in ("ok", "warn", "bad") else ""
        self.table.setVisible(bool(lines))
        self.table.fill(head, [(row.get("note") or "", [
            (cell, ink(row) if n == 3 else ink(old.get(row["key"])) if n == 4 else "")
            for n, cell in enumerate(cells)]) for row, cells in lines])
        self.compare.setVisible(bool(others and lines))
        self.compare_box.clear()
        for one in others:
            self.compare_box.addItem(cc.kept_title(one), one["ended"])
        self.compare_box.addItem("Don't compare", "")
        self.compare_box.setCurrentIndex(others.index(before) if before else len(others))
        about = [f"<b>{html.escape(self._shown['when'])}</b>"]
        if said.get("software"):
            about.append(f"<b>Software of the switch:</b> {html.escape(said['software'])}")
        about += [f"<span style='color:{color('note', self)}'>{html.escape(note)}</span>"
                  for note in cc.notes_of(said)]
        self.facts.setText("<br>".join(about))

    def _text(self) -> str:
        shown = self._shown
        return cc.check_text(f"{self.TITLE}. {shown['title']}", shown["when"], shown["report"],
                             self._before())

    def _file(self, made: str) -> tuple:
        shown = self._shown
        return cc.file_name(self.switch["name"]), cc.check_file(
            f"{self.TITLE}. {shown['title']}", shown["when"], shown["report"], self._before(), made)


class SpeedWindow(QDialog):
    """Takes a BGP neighbour down, and measures when the switch reports it."""
    told = pyqtSignal(str)

    def __init__(self, check: CheckWindow):
        super().__init__(check)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self._check, self._tab, self.switch = check, check._tab, check.switch
        name = self.switch["name"]
        self.setWindowTitle(f"Test Speed: {name}")
        self._sessions: List[cc.Session] = []
        self._stopped = self._busy = False
        what = QLabel(f"netgen takes one of its own BGP neighbours down, and measures how long {name} "
                      "takes to report it. BGP comes back after some seconds. Its routes are gone "
                      "meanwhile. Nothing is changed on the switch.")
        what.setWordWrap(True)
        self.session_box = QComboBox()
        self.session_box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.session_box.setMinimumContentsLength(34)
        self.session_box.currentIndexChanged.connect(self._say_which)
        self.limit = QDoubleSpinBox()
        self.limit.setRange(0.1, 60)
        self.limit.setDecimals(1)
        self.limit.setSuffix(" s")
        self.limit.setValue(1)
        self.limit.setToolTip("It has to be reported within this time.")
        form = WideForm()
        form.addRow("BGP neighbour:", self.session_box)
        form.addRow("Limit:", self.limit)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.status.setMinimumHeight(54)
        self.status.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        self.bar.setTextVisible(False)
        self.start_button = QPushButton("Start")
        self.start_button.setAutoDefault(False)
        self.start_button.clicked.connect(self.start)
        self.close_button = QPushButton("Close")
        self.close_button.setAutoDefault(False)
        self.close_button.clicked.connect(self.reject)
        bottom = QHBoxLayout()
        bottom.addStretch(1)
        bottom.addWidget(self.start_button)
        bottom.addWidget(self.close_button)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(12)
        layout.addWidget(what)
        layout.addLayout(form)
        layout.addWidget(self.bar)
        layout.addWidget(self.status, 1)
        layout.addLayout(bottom)
        self.resize(560, 320)
        self.told.connect(lambda text: self._say(text, "note") if self._busy else None)
        self._look()

    def _say(self, text: str, level: str = "note") -> None:
        self.status.setStyleSheet(f"color: {color(level, self)};" if level else "")
        self.status.setText(text)

    def _work(self, busy: bool) -> None:
        self._busy = busy
        self.bar.setVisible(busy)
        self.start_button.setEnabled(not busy and bool(self._sessions))
        self.session_box.setEnabled(not busy and bool(self._sessions))
        self.limit.setEnabled(not busy)

    def done(self, result: int) -> None:
        self._stopped = True        # BGP comes back by itself
        super().done(result)

    # ------------------------------------------------- which session it can be

    def _look(self) -> None:
        self._work(True)
        self._say("Looks for BGP between your devices and the switch…")
        servers, collector = self._tab._online(), self._tab.collector()

        def one(server):
            return tc.ask(collector, cc.check_path(self.switch["id"])) if server is None else \
                tc.ask(server, "/api/telemetry/sessions")
        in_background(self, lambda: side_by_side(one, [None, *servers]),
                      lambda answers, error: self._found(servers, answers, error))

    def _found(self, servers, answers, error) -> None:
        name = self.switch["name"]
        if error or answers[0].error:
            self._work(False)
            self._say(str(error) if error else cc.reason(answers[0]), "bad")
            return
        there = answers[0].data
        found = {s: a.data.get("sessions") or [] for s, a in zip(servers, answers[1:]) if not a.error}
        names = self._tab.names()
        faults = [f"{names.get(s, s)} " + ("needs a newer netgen for this." if a.older else
                                           f"did not answer: {a.error}.")
                  for s, a in zip(servers, answers[1:]) if a.error]
        before = self.session_box.currentData()
        self._sessions = cc.sessions_with(there.get("sessions") or [], found)
        self.session_box.clear()
        for one in self._sessions:
            self.session_box.addItem(f"{one.device} on {names.get(one.server, tc.host_of(one.server))}, "
                                     f"{one.own} to {one.neighbor}", one)
        if before in self._sessions:
            self.session_box.setCurrentIndex(self._sessions.index(before))
        self._work(False)
        if self._sessions:
            self._say_which()
            return
        kind = dict(tc.KIND_NAMES).get("sessions", "neighbours")
        has = [s for s in there.get("sessions") or () if s.get("up")]
        why = (f"{name} is not asked for its neighbours. Tick \"{kind}\" in Edit…, and wait some "
               "seconds." if not there.get("asks_for_sessions") else
               f"{name} reports no BGP neighbour that is up. Add a device with BGP to it, and wait "
               "until it is up." if not has else
               f"None of the {len(has)} BGP neighbours that {name} reports is a device of a server "
               "that is online, and up there too.")
        self._say(" ".join([why, *faults]), "warn")

    def _say_which(self, _index: int = 0) -> None:
        one = self.session_box.currentData()
        if one and not self._busy:
            self._say("" if one.only else
                      f"{one.device} has more than one BGP neighbour. Choose the one with the address "
                      f"of {self.switch['name']}: {one.neighbor}?", "warn")

    # ---------------------------------------------------------------- the test

    def start(self) -> None:
        one = self.session_box.currentData()
        if one is None or self._busy:
            return
        self._work(True)
        servers, collector, limit = self._tab._online(), self._tab.collector(), self.limit.value()
        about = cc.about_of(self.switch, self._check._answers)

        def work():
            runs = [str(t["name"]) for said in side_by_side(
                lambda s: tc.ask(s, "/api/telemetry/tests", seconds=15), servers) if not said.error
                for t in said.data.get("tests") or () if t.get("ended_ago") is None]
            load = "" if not runs else f'the stream "{runs[0]}" ran' if len(runs) == 1 else \
                f"{len(runs)} streams ran"
            return cc.speed_test(collector, self.switch["id"], one, limit, load, about,
                                 self.told.emit, lambda: self._stopped)
        in_background(self, work, lambda said, error: self._ended(one, said, error))

    def _ended(self, one: cc.Session, said: Optional[Dict[str, Any]], error) -> None:
        self._work(False)
        if error:
            self._say(tc.sentence(str(error)) if not isinstance(error, cc.Stopped) else "", "bad")
            return
        row = said["row"]
        reported = row["reported"][:1].lower() + row["reported"][1:]
        text = f"{cc.MARKS[row['level']]} {row['result']}: {reported}."
        text = f"{text} {row['note']}".strip()
        self._say(f"{text} Waits until BGP is up again…", row["level"])
        self._check.look()

        def back(up, _error):
            if not self._busy:
                self._say(f"{text} " + ("BGP is up again." if up else
                                        "BGP is not up again yet. That can take some minutes."),
                          row["level"])
        in_background(self, lambda: cc.is_back(one, stopped=lambda: self._stopped or self._busy), back)
