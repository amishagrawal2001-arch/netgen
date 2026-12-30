"""What a switch sends: its ports, its neighbours and its queues, and all of it
by the names in the database. Now, over time as a table, and as charts."""
from __future__ import annotations

import html
import os
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PyQt5.QtCore import QEvent, Qt, QTimer
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (
    QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMessageBox, QPushButton, QSizePolicy, QStackedWidget,
    QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget)

from utils import telemetry_client as tc
from utils import telemetry_series as ts
from utils.devices_tab_background import in_background
from widgets.dpdk_cards import color
from widgets.l2_emulation_tab import FilterOverlay, StatusLine
from widgets.telemetry_chart import Charts

RIGHT = Qt.AlignRight | Qt.AlignVCenter
NOW, OVER_TIME, GRAPH = 0, 1, 2
MOST_ROWS = 3000
WEB_PAGE, SPREADSHEET = "Web page with charts (*.html)", "Table for Excel (*.csv)"
VIEW = ("QPushButton { border: 1px solid #94a3b8; border-radius: 6px; padding: 4px 14px; }"
        "QPushButton:checked { background: #2563eb; border-color: #2563eb; color: white; }"
        "QPushButton:focus { border-color: #2563eb; }")


def why_not(answer: tc.Answer) -> str:
    """Why there are no values over time, or \"\""""
    if answer.older:
        return ("This netgen server can't give values over time yet. Upgrade it: Install → "
                "Install / Upgrade Server…")
    return tc.sentence(answer.error) if answer.error else ""


class Cell(QTableWidgetItem):
    """A text, and what it is sorted by"""

    def __init__(self, text: str, by: Any = None, look: str = "", right: bool = False):
        super().__init__(text)
        self.by = text.lower() if by is None else by
        if text not in ("", "—"):
            self.setToolTip(text)
        if right:
            self.setTextAlignment(RIGHT)
        if look:
            self.setForeground(QColor(color(look)))
        if look == "bad":
            font = self.font()
            font.setBold(True)
            self.setFont(font)

    def __lt__(self, other) -> bool:
        try:
            return self.by < other.by
        except TypeError:
            return str(self.by) < str(other.by)


def number(value: Optional[float], text: str) -> Cell:
    return Cell(text, -1.0 if value is None else float(value), right=True)


def counted(value: Optional[float], more: float) -> Cell:
    """How many so far. Red while they get more."""
    if value is None:
        return Cell("—", -1.0, right=True)
    rises = f"  +{tc.scaled(max(more, 1), '')}/s" if more > 0 else ""
    return Cell(tc.number_text(value) + rises, value + more * 1e15, "bad" if rises else "", True)


def rate(bits: Optional[float], speed: Optional[float]) -> Cell:
    text = tc.scaled(bits, "bit/s")
    if bits and speed and bits / speed >= 0.01:
        text += f" · {min(100, bits / speed * 100):.0f} %"
    return number(bits, text)


class Choice(QComboBox):
    """A list to choose from that stays small, however many and long its
    entries are. That of macOS is as wide as the longest one, over the whole
    screen, and shows all of them."""

    def __init__(self, width: int):
        super().__init__()
        self.setStyleSheet("QComboBox { combobox-popup: 0; }")
        self.setMaxVisibleItems(16)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setMinimumContentsLength(12)
        self.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.setMaximumWidth(width)

    def fill(self, entries: List[Tuple[str, str]], chosen: Any) -> None:
        """`entries`: (text, key). Without `chosen` among them it is the first."""
        if entries != [(self.itemText(n), self.itemData(n)) for n in range(self.count())]:
            quiet = self.blockSignals(True)
            self.clear()
            for number_, (text, key) in enumerate(entries):
                self.addItem(text, key)
                self.setItemData(number_, text, Qt.ToolTipRole)
            self.blockSignals(quiet)
        self.setCurrentIndex(max(0, self.findData(chosen)))


class Page(QWidget):
    """A table with the lines of one kind"""

    def __init__(self, columns: Sequence[Tuple[str, int]], stretch: int, empty: str):
        super().__init__()
        self.table = QTableWidget(0, len(columns))
        self.table.setHorizontalHeaderLabels([name for name, _width in columns])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        header = self.table.horizontalHeader()
        for column, (_name, width) in enumerate(columns):
            self.table.setColumnWidth(column, width)
        # This column takes the room that is left, but never less than its own
        # width: in the stretch mode of Qt nothing of its text would be left.
        self._stretch, self._least = stretch, columns[stretch][1]
        self.table.viewport().installEventFilter(self)
        header.sectionResized.connect(
            lambda column, _old, _new: column != self._stretch and self._fit())
        header.setSortIndicator(-1, Qt.AscendingOrder)
        self.table.setSortingEnabled(True)
        self.empty = FilterOverlay(self.table, empty)
        self.words: List[str] = []
        self.shown: List[bool] = []     # by the number of the line
        self.layout_ = QVBoxLayout(self)
        self.layout_.setContentsMargins(6, 6, 6, 6)
        self.layout_.addWidget(self.table, 1)

    def eventFilter(self, watched, event) -> bool:
        if event.type() == QEvent.Resize:
            self._fit()
        return super().eventFilter(watched, event)

    def _fit(self) -> None:
        if self._stretch < 0:
            return
        others = sum(self.table.columnWidth(c) for c in range(self.table.columnCount())
                     if c != self._stretch)
        self.table.setColumnWidth(self._stretch, max(
            self._least, self.table.viewport().width() - others))

    def fill(self, lines: List[Tuple[str, bool, List[Cell]]]) -> None:
        """`lines`: (its key, whether to show it, its cells)"""
        chosen, header = self.chosen(), self.table.horizontalHeader()
        place = self.table.verticalScrollBar().value()
        by, order = header.sortIndicatorSection(), header.sortIndicatorOrder()
        quiet = self.table.blockSignals(True)
        self.table.setUpdatesEnabled(False)
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(lines))
        self.shown = [show for _key, show, _cells in lines]
        for number_, (key, _show, cells) in enumerate(lines):
            cells[0].setData(Qt.UserRole, (key, number_))
            for column, cell in enumerate(cells):
                self.table.setItem(number_, column, cell)
        header.setSortIndicator(by if by < self.table.columnCount() else -1, order)
        self.table.setSortingEnabled(True)
        for row in range(self.table.rowCount()):
            if chosen and self.key_at(row) == chosen:
                self.table.selectRow(row)
        self.table.blockSignals(quiet)
        self.apply_filter(self.words)
        self.table.verticalScrollBar().setValue(place)
        self.table.setUpdatesEnabled(True)

    def set_columns(self, columns: Sequence[Tuple[str, int]]) -> None:
        """Other ones, when they are others: the user may have moved them."""
        names = [name for name, _width in columns]
        if names == [self.table.horizontalHeaderItem(c).text()
                     for c in range(self.table.columnCount())]:
            return
        header, self._stretch = self.table.horizontalHeader(), -1
        self.table.setRowCount(0)
        self.table.setColumnCount(len(names))
        self.table.setHorizontalHeaderLabels(names)
        for column, (_name, width) in enumerate(columns):
            header.setSectionResizeMode(column, QHeaderView.Interactive)
            self.table.setColumnWidth(column, width)
        header.setSortIndicator(-1, Qt.AscendingOrder)
        header.setStretchLastSection(False)

    def key_at(self, row: int) -> str:
        return self.table.item(row, 0).data(Qt.UserRole)[0]

    def chosen(self) -> str:
        rows = self.table.selectionModel().selectedRows()
        return self.key_at(rows[0].row()) if rows else ""

    def apply_filter(self, words: List[str]) -> None:
        """A line that is looked for by a word is shown in any case."""
        self.words = words
        for row in range(self.table.rowCount()):
            text = " ".join(self.table.item(row, c).text()
                            for c in range(self.table.columnCount())).lower()
            hit = all(w in text for w in words)
            self.table.setRowHidden(row, not (hit and (
                words or self.shown[self.table.item(row, 0).data(Qt.UserRole)[1]])))
        self.empty.refresh()


class Kind(QStackedWidget):
    """One tab: its values now, the same over time, and as charts"""

    def __init__(self, page: Page, kind: str, name: str):
        super().__init__()
        self.page, self.kind, self.name = page, kind, name
        self.times = Page([("Time", 150)], 0, "")
        self.times.layout_.setContentsMargins(6, 6, 6, 6)
        self.charts = Charts()
        for part in (page, self.times, self.charts):
            self.addWidget(part)

    def say(self, text: str) -> None:
        """Instead of a table and charts"""
        self.times.fill([])
        self.times.empty.set_message(text)
        self.charts.show_all([], None, text)


class ValuesWindow(QDialog):
    def __init__(self, window, server: str, switch_id: str, name: str, note: str = ""):
        """`note`: what the switch does not send"""
        super().__init__(window)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle(f"Values: {name}")
        self.server, self.switch_id, self.name, self.note = server, switch_id, name, note
        self._asking, self._said, self._now = False, None, None
        self._saving = False
        self._ahead = 0.0           # how much this computer's clock is ahead of the server's
        self._looking, self._looked, self._shown = None, 0.0, None
        self._rows: Dict[str, Tuple[str, str, Dict[str, str]]] = {}     # of All Values

        self.summary = QLabel("Asking the server…")
        self.summary.setWordWrap(True)
        self.views = QButtonGroup(self)
        for number_, (text, tip) in enumerate((
                ("Now", "The last values"), ("Over Time", "The values of a time as a table"),
                ("Graph", "The values of a time as charts"))):
            button = QPushButton(text, self)
            button.setCheckable(True)
            button.setAutoDefault(False)
            button.setToolTip(tip)
            button.setStyleSheet(VIEW)
            self.views.addButton(button, number_)
        self.views.button(NOW).setChecked(True)
        self.views.buttonClicked.connect(lambda _button: self._changed())
        self.range = QComboBox()
        for minutes, text in ts.RANGES:
            self.range.addItem(f"Last {text}", minutes)
        self.range.setCurrentIndex(self.range.findData(15))
        self.range.setToolTip("For Over Time, Graph and the report")
        self.range.currentIndexChanged.connect(lambda _n: self._changed())
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Filter: a port, a neighbour…")
        self.filter.setClearButtonEnabled(True)
        self.filter.textChanged.connect(self._apply_filter)
        self.all_ports = QCheckBox("Also ports that are down")
        self.all_ports.toggled.connect(self._fill)
        self.what = Choice(260)         # in All Values: which one
        self.what.activated.connect(self._what_picked)
        self.picker = Choice(460)       # which port, queue or place
        self.picker.activated.connect(self._picked)

        self.ports = Page([("Port", 104), ("State", 76), ("Speed", 62), ("Connected to", 200),
                           ("In", 152), ("Out", 152), ("Packets/s in", 108), ("Packets/s out", 114),
                           ("Drops", 214), ("Errors", 84), ("Time", 84)], 3, "Asking the server…")
        self.details = QLabel()
        self.details.setTextFormat(Qt.RichText)
        self.details.setTextInteractionFlags(Qt.TextSelectableByMouse)
        # The room of its four lines from the start: the table must not jump.
        self.details.setMinimumHeight(4 * self.fontMetrics().height() + 14)
        self.details.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.ports.layout_.addWidget(self.details)
        self.ports.table.itemSelectionChanged.connect(self._show_details)
        self.neighbors = Page([("Protocol", 110), ("Neighbour", 320), ("State", 120),
                               ("Time", 100)], 1, "")
        self.queues = Page([("Port", 120), ("Queue", 70), ("Out", 130), ("Packets/s out", 110),
                            ("Drops", 214), ("ECN marked", 130), ("Waiting", 110), ("Time", 84)],
                           0, "")
        self.everything = Page([("What", 210), ("Where", 320), ("Value", 190), ("Per second", 110),
                                ("Time", 84), ("Name in the database", 290)], 1,
                               "The switch has sent nothing yet.")
        self.not_zero = QCheckBox("Hide zeros")
        self.not_zero.toggled.connect(self._fill)
        self.everything.layout_.insertWidget(0, self.not_zero)
        self.tabs = QTabWidget()
        self.kinds = [Kind(page, kind, title) for page, kind, title in (
            (self.ports, "ports", "Ports"), (self.neighbors, "neighbors", "Neighbours"),
            (self.queues, "queues", "Queues"), (self.everything, "values", "All Values"))]
        for kind in self.kinds:
            self.tabs.addTab(kind, kind.name)
            kind.page.table.cellDoubleClicked.connect(lambda _row, _column: self.show_view(GRAPH))
        self.tabs.currentChanged.connect(lambda _n: self._changed())

        self.status = StatusLine()
        self.save_button = QPushButton("Download Report…")
        self.save_button.setAutoDefault(False)
        self.save_button.setToolTip("The values now and over the chosen time: as a web page with "
                                    "charts, or as a table for Excel")
        self.save_button.clicked.connect(lambda _c=False: self.save())
        self.save_button.setEnabled(False)
        close = QPushButton("Close")
        close.setAutoDefault(False)
        close.clicked.connect(self.reject)
        top, bottom = QHBoxLayout(), QHBoxLayout()
        top.setSpacing(8)
        for button in self.views.buttons():
            top.addWidget(button)
        top.addWidget(self.range)
        top.addWidget(self.filter, 1)
        top.addWidget(self.what, 1)
        top.addWidget(self.picker, 1)
        top.addWidget(self.all_ports)
        top.addStretch(0)
        bottom.addWidget(self.status, 1)
        bottom.addWidget(self.save_button)
        bottom.addWidget(close)
        layout = QVBoxLayout(self)
        layout.addWidget(self.summary)
        layout.addLayout(top)
        layout.addWidget(self.tabs, 1)
        layout.addLayout(bottom)
        screen = window.screen().availableGeometry()
        self.resize(min(1400, screen.width() - 40), min(700, screen.height() - 80))
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.refresh)
        self._timer.start(5000)
        self._show_details()
        self._changed()
        self.refresh()

    # ------------------------------------------------------------- the view

    @property
    def view(self) -> int:
        return self.views.checkedId()

    @property
    def kind(self) -> Kind:
        return self.tabs.currentWidget()

    @property
    def minutes(self) -> int:
        return self.range.currentData()

    def show_view(self, view: int) -> None:
        self.views.button(view).setChecked(True)
        self._changed()

    def _changed(self) -> None:
        """Another view, tab or time"""
        now, kind = self.view == NOW, self.kind
        kind.setCurrentIndex(self.view)
        self.filter.setVisible(now)
        self.all_ports.setVisible(kind.kind == "ports")
        self.what.setVisible(not now and kind.kind == "values")
        self.picker.setVisible(not now and kind.kind != "neighbors")
        if self._now is None:
            return
        if now:
            self.status.setText("Read again every 5 seconds")
        else:
            self._fill_picker(kind.page.chosen() or None)
            self._look()

    def _picked(self, _number: int) -> None:
        """What is chosen here is chosen in the table too."""
        key, table = self.picker.currentData(), self.kind.page.table
        quiet = table.blockSignals(True)
        table.clearSelection()
        for row in range(table.rowCount()):
            if key and self.kind.page.key_at(row) == key:
                table.selectRow(row)
        table.blockSignals(quiet)
        self._show_details()
        self._look()

    def _what_picked(self, _number: int) -> None:
        """Another value: first at all of its places"""
        self._fill_picker("")
        self._picked(0)

    def _fill_picker(self, choose: Optional[str] = None) -> None:
        """`choose`: the line that is selected in the table"""
        if self._now is None:
            return
        kind, now, down = self.kind.kind, self._now, self.all_ports.isChecked()
        if kind == "ports":
            entries = [("All ports", "")] + [
                (p.port + (f"   to {p.beside}" if p.beside else ""), p.port) for p in now.ports
                if p.busy or down or p.port == choose]
        elif kind == "queues":
            entries = [("All queues", "")] + [
                (f"{q.port}, queue {q.queue}", f"{q.port} queue {q.queue}") for q in now.queues]
        elif kind == "neighbors":
            entries, choose = [("", "")], ""
        else:
            names = {name: tc.value_name(name) for name, _where, _labels in self._rows.values()
                     if ts.can_be_drawn(name)}
            name = self._rows[choose][0] if choose in self._rows else ""
            if name not in names:       # one that says nothing over time, or none
                name, choose = self.what.currentData(), "" if choose == "" else None
            self.what.fill(sorted(((text, name) for name, text in names.items()),
                                  key=lambda e: tc.natural(e[0])), name)
            name = self.what.currentData()
            entries = sorted(((where or "The switch", key) for key, (one, where, _labels)
                              in self._rows.items() if one == name), key=lambda e: tc.natural(e[0]))
            if len(entries) > 1:
                entries.insert(0, (f"All {len(entries)}", ""))
        self.picker.fill(entries, self.picker.currentData() if choose is None else choose)

    def _value(self, key: str) -> Tuple[str, Optional[Dict[str, str]]]:
        """(name, labels) of what is chosen in All Values. Labels are None for
        all of its places."""
        name, _where, labels = self._rows.get(key, (self.what.currentData() or "", "", None))
        return name, labels

    # ------------------------------------------------------------- to ask

    def refresh(self) -> None:
        if self.view != NOW and self._now is not None and \
                time.monotonic() - self._looked >= max(10, self.minutes / 8):
            self._look()
        if self._asking:
            return
        self._asking = True
        in_background(self, lambda: tc.ask(self.server, tc.values_path(self.switch_id), seconds=15),
                      self._answered)

    def _answered(self, answer, error) -> None:
        self._asking = False
        why = str(error) if error else answer.error
        if why:
            why = tc.sentence(why)
            self.status.setText(why + (" The values are from before." if self._said else ""))
            if not self._said:
                self.summary.setText("")
                for page in (self.ports, self.everything):
                    page.empty.set_message(why)
            return
        first = self._now is None
        self._said, self._now = answer.data, tc.overview(answer.data)
        self._ahead = time.time() - answer.data["now"] if answer.data.get("now") else 0.0
        self.save_button.setEnabled(not self._saving)
        self.ports.empty.set_message("The switch has sent nothing about its ports yet.")
        self._fill()
        if self.view == NOW:
            self.status.setText(f"Read at {time.strftime('%H:%M:%S')}, and again every 5 seconds")
        elif first:
            self._changed()

    def _wanted(self) -> Tuple[Kind, str, int, int]:
        """(tab, what is chosen there, minutes, in how many steps). A table of
        all ports has a line for each at each moment, so it has fewer moments."""
        key = self.picker.currentData() or (
            self.what.currentData() if self.kind.kind == "values" else "") or ""
        many = self.view == OVER_TIME and not self.picker.currentData() \
            and self.kind.kind != "neighbors"
        return self.kind, key, self.minutes, 60 if many else 240

    def _look(self) -> None:
        """Ask for the values over time that the window is to show."""
        if self._now is None:
            return
        wanted = self._wanted()
        if self._looking:
            return              # what is wanted then is asked for after this answer
        kind, key, minutes, points = wanted
        where: Dict[str, str] = {}
        if kind.kind == "values":
            name, labels = self._value(key)
            if not name:
                kind.say("The switch has sent nothing yet.")
                return
            names, where = [name], labels or {}
        else:
            names = ts.names_for(kind.kind)
            if key:
                port, _word, queue = key.partition(" queue ")
                where = {"port": port, **({"queue": queue} if queue else {})}
        if self._shown != wanted:
            kind.say("Asking the server…")
        self._looking, self._looked = wanted, time.monotonic()
        path = ts.path(self.switch_id, minutes, names, where, points)

        def answered(answer, error):
            asked, self._looking = self._looking, None
            if self.view == NOW:
                return
            if asked != self._wanted():
                self._look()
                return
            why = str(error) if error else why_not(answer)
            if why:
                self.status.setText(why)
                if self._shown != asked:
                    kind.say(why)
                return
            self._show(asked, ts.read(answer.data))
        in_background(self, lambda: tc.ask(self.server, path, seconds=40), answered)

    # ------------------------------------------------------------ over time

    def _show(self, wanted, history: ts.History) -> None:
        kind, key = wanted[:2]
        span, more = history.end - history.start, 0
        heads: List[Tuple[str, int]] = []
        rows: List[Tuple[str, bool, List[Cell]]] = []
        name, labels = self._value(key) if kind.kind == "values" else (
            "switch_session_up" if kind.kind == "neighbors" else "", None)
        if name.endswith("_up"):
            found = ts.strips(history, name, labels)
            what: List[Any] = [found] if found else []
            heads = [("Since", 150), ("Neighbour" if kind.kind == "neighbors" else "Where", 320),
                     ("State", 180), ("For", 140)]
            rows = [(f"{at} {name}", True, [
                Cell(tc.clock(at, span), at), Cell(name, tc.natural(name)),
                Cell(ts.state_text(up), 2, "note") if up is None else
                Cell("● Up", 1, "ok") if up else Cell("■ Down", 0, "bad"),
                Cell(tc.span_text(lasts), lasts, right=True)])
                for at, name, up, lasts in ts.changes(found)]
        elif kind.kind == "values":
            what, unit = ts.value_chart(history, name, labels), ts.value_unit(name)
            many = labels is None
            heads = [("Time", 150), *([("Where", 320)] if many else []), (tc.value_name(name), 240)]
            lines = sorted(((at, where, value) for where, points in ts.values_of(
                history, name, labels) for at, value in points),
                key=lambda v: (-v[0], tc.natural(v[1])))
            more = max(0, len(lines) - MOST_ROWS)
            rows = [(f"{at} {where}", True, [
                Cell(tc.clock(at, span), at), *([Cell(where or "The switch", tc.natural(where))] if many else []),
                number(value, ts.value_text(value, unit))])
                for at, where, value in lines[:MOST_ROWS]]
        else:
            only: Optional[List[str]] = [key] if key else None
            if not key and kind.kind == "ports":
                only = [p.port for p in self._now.ports if p.busy or self.all_ports.isChecked()]
            if key and kind.kind == "ports":
                what = ts.port_charts(history, key)
            elif key:
                what = ts.queue_charts(history, *key.split(" queue "))
            else:
                what = ts.all_charts(history, kind.kind, only)
            names, units, lines = ts.table(history, kind.kind, only)
            more = max(0, len(lines) - MOST_ROWS)
            heads = [("Time", 150), *([] if key else [(kind.name[:-1], 170)]),
                     *((name, 118) for name in names)]
            rows = [(f"{at} {name}", True, [
                Cell(tc.clock(at, span), at), *([] if key else [Cell(name, tc.natural(name))]),
                *(number(v, ts.rate_text(v, u)) for v, u in zip(values, units))])
                for at, name, values in lines[:MOST_ROWS]]
        if not what:
            kind.say(f"Nothing was received in the last {self.range.currentText()[5:]}.")
        else:
            kind.times.set_columns(heads)
            kind.times.fill(rows)
            kind.charts.show_all(what, history)
        self._shown = wanted
        times = [at for one in history.series for at, _v in one["points"]]
        self.status.setText(" ".join(filter(None, (
            f"A value every {tc.span_text(history.step)}."
            if kind.kind != "neighbors" else f"Looked at every {tc.span_text(history.step)}.",
            f"Rates are the mean of the last {tc.span_text(history.mean)}."
            if history.mean and any(s["name"].endswith("_total") for s in history.series) else "",
            f"The first one is from {tc.clock(min(times), span)}." if times
            and min(times) - history.start > 2 * history.step else "",
            f"{more:,} older lines are left out: choose one for all of its values."
            if more and self.view == OVER_TIME else ""))))

    # ------------------------------------------------------------- the report

    def save(self) -> None:
        """The report as a file"""
        if self._now is None:
            return
        folder = os.path.expanduser("~/Downloads")
        path, kind = QFileDialog.getSaveFileName(
            self, f"Report of the {self.range.currentText().lower()}",
            os.path.join(folder, ts.file_name(self.name)), f"{WEB_PAGE};;{SPREADSHEET}")
        if not path:
            return
        as_csv = path.lower().endswith(".csv") or (
            kind == SPREADSHEET and not path.lower().endswith((".html", ".htm")))
        if kind == SPREADSHEET and path == os.path.join(folder, ts.file_name(self.name)):
            path = path[:-len("html")] + "csv"      # the kind was changed, not the name
            as_csv = True
        elif not os.path.splitext(path)[1]:
            path += ".csv" if as_csv else ".html"
        minutes, self._saving = self.minutes, True
        self.save_button.setEnabled(False)
        self.status.setText(f"Makes the report of the {self.range.currentText().lower()}…")

        def saved(why, error):
            self._saving = False
            self.save_button.setEnabled(True)
            why = str(error) if error else why
            self.status.setText("The report was not saved." if why else f"Saved: {path}")
            if why:
                QMessageBox.warning(self, "Download Report",
                                    f"The report could not be saved. {why}")
        in_background(self, lambda: self._write(path, as_csv, minutes), saved)

    def _write(self, path: str, as_csv: bool, minutes: int) -> str:
        """Why it did not work, or "". Not in the window's thread."""
        latest = tc.ask(self.server, tc.values_path(self.switch_id), seconds=15)
        if latest.error:
            return tc.sentence(latest.error)
        now = tc.overview(latest.data)
        ahead = time.time() - latest.data["now"] if latest.data.get("now") else 0.0
        names = [name for kind in ("ports", "queues", "neighbors") for name in ts.names_for(kind)]
        if as_csv:
            others = sorted({row["name"] for row in latest.data["values"]} - set(names))
            names += [n for n in others if n.startswith("switch_") and not n.endswith(
                ("_info", "_ifindex", "_speed_bits_per_second"))]
        history = None
        for at in range(0, len(names), 16):
            answer = tc.ask(self.server, ts.path(self.switch_id, minutes, names[at:at + 16], {}),
                            seconds=60)
            if why_not(answer):
                return why_not(answer)
            part = ts.read(answer.data)
            history = part if history is None else history._replace(
                series=history.series + part.series)
        if as_csv:
            busy = {p.port for p in now.ports if p.busy}
            text = ts.csv_file(history._replace(series=[
                s for s in history.series if s["labels"].get("port") in busy | {None}]))
        else:
            text = ts.report_html(self.name, tc.host_of(self.server), latest.data, history,
                                  self.note, f"Made by netgen, {time.strftime('%Y-%m-%d %H:%M')}",
                                  ahead)
        try:
            # Excel reads a CSV as UTF-8 only with this mark in front.
            with open(path, "w", encoding="utf-8-sig" if as_csv else "utf-8", newline="") as f:
                f.write(text)
        except OSError as exc:
            return tc.sentence(str(exc.strerror or exc))
        return ""

    # ------------------------------------------------------------ to show

    def _time(self, at: Optional[float]) -> Cell:
        """When it was stored. One that did not come any more stands out."""
        old = at and self._said.get("now") and self._said["now"] - at > 60
        return Cell(tc.clock(at + self._ahead) if at else "—", at or 0.0,
                    "warn" if old else "", True)

    def _fill(self, *_args) -> None:
        if self._now is None:
            return
        now, down = self._now, self.all_ports.isChecked()
        good = now.level == "good"
        self.summary.setText(
            f"<b style='color:{color('ok' if good else 'bad', self)};'>{'●' if good else '■'} "
            f"{html.escape(now.text)}.</b>" * bool(now.text)
            + (f"<br><span style='color:{color('note', self)};'>{html.escape(self.note)}</span>"
               if self.note else ""))
        self.ports.fill([(p.port, p.busy or down, [
            Cell(p.port, tc.natural(p.port)),
            Cell("—", 2) if p.up is None else Cell("● Up", 0, "ok") if p.up else Cell("○ Down", 1),
            number(p.speed, tc.speed_text(p.speed) or "—"), Cell(p.beside),
            rate(p.in_bits, p.speed), rate(p.out_bits, p.speed),
            number(p.in_packets, tc.scaled(p.in_packets, "")),
            number(p.out_packets, tc.scaled(p.out_packets, "")),
            counted(p.drops, p.more_drops), counted(p.errors, p.more_errors), self._time(p.at)])
            for p in now.ports])
        self.neighbors.fill([(f"{n.protocol} {n.neighbor}", True, [
            Cell(n.protocol), Cell(n.neighbor, tc.natural(n.neighbor)),
            Cell("● Up", 1, "ok") if n.up else Cell("■ Down", 0, "bad"), self._time(n.at)])
            for n in now.neighbors])
        self.queues.fill([(f"{q.port} queue {q.queue}", True, [
            Cell(q.port, tc.natural(f"{q.port} {q.queue}")), number(_int(q.queue), q.queue),
            rate(q.out_bits, None), number(q.out_packets, tc.scaled(q.out_packets, "")),
            counted(q.drops, q.more_drops), number(q.marked, tc.number_text(q.marked)),
            number(q.used, tc.scaled(q.used, "B")), self._time(q.at)]) for q in now.queues])
        self._rows, lines = {}, []
        for row, had in zip(tc.value_rows(self._said, self._ahead), self._said["values"]):
            what, where, value, per_second, _when, name = row
            labels = had.get("labels") or {}
            key = " ".join([name, *(f"{k}={v}" for k, v in sorted(labels.items()))])
            self._rows[key] = (name, where, labels)
            place = Cell(where, tc.natural(where))
            place.setToolTip("\n".join(f"{k.replace('_', ' ')}: {v}"
                                       for k, v in labels.items() if v))
            lines.append((key, not (self.not_zero.isChecked() and value.split(" ")[0] == "0"), [
                Cell(what), place, number(had.get("value"), value),
                number(had.get("rate"), per_second), self._time(had.get("time")), Cell(name)]))
        self.everything.fill(lines)
        for page, title, count in ((self.neighbors, "Neighbours", len(now.neighbors)),
                                   (self.queues, "Queues", len(now.queues))):
            at = next(n for n, kind in enumerate(self.kinds) if kind.page is page)
            self.tabs.setTabText(at, f"{title} ({count})")
            self.tabs.setTabVisible(at, bool(count))
        self._show_details()
        if self.view != NOW:
            self._fill_picker()

    def _apply_filter(self, *_args) -> None:
        words = self.filter.text().lower().split()
        for page in (self.ports, self.neighbors, self.queues, self.everything):
            page.apply_filter(words)

    def _show_details(self) -> None:
        """All counters of the selected port, exactly"""
        port = next((p for p in (self._now.ports if self._now else ())
                     if p.port == self.ports.chosen()), None)
        quiet = color("note", self)
        if port is None:
            self.details.setText(f"<span style='color:{quiet};'>Select a port for all of its "
                                 "counters. A double-click shows its graph.</span>")
            return
        columns = [("Packets", "packets_total"), ("Bytes", "bytes_total"),
                   ("Drops", "discards_total"), ("Errors", "errors_total"),
                   ("Bad checksums", "fcs_errors_total"), ("Pause frames", "pause_frames_total")]
        columns = [(name, end) for name, end in columns
                   if any(f"{way}_{end}" in port.totals for way in ("in", "out"))]
        if not columns:
            self.details.setText(f"<b>{html.escape(port.port)}</b> &nbsp; <span style='color:{quiet};'>"
                                 "The switch sends no counters of this port.</span>")
            return

        def line(name, way):
            cells = []
            for _title, end in columns:
                value = port.totals.get(f"{way}_{end}")
                text = tc.number_text(value) + (
                    f" ({tc.scaled(value, 'B')})" if end == "bytes_total" and value else "")
                cells.append(f"<td align='right' style='padding-left:22px;'>{text}</td>")
            return f"<tr><td>{name}</td>{''.join(cells)}</tr>"
        heads = "".join(f"<td align='right' style='padding-left:22px; color:{quiet};'>{name}</td>"
                        for name, _end in columns)
        self.details.setText(
            f"<b>{html.escape(port.port)}</b> &nbsp; <span style='color:{quiet};'>All that it "
            "counted since its counters were cleared on the switch</span>"
            f"<table><tr><td></td>{heads}</tr>{line('In', 'in')}{line('Out', 'out')}</table>")


def _int(text: str) -> Optional[float]:
    return float(text) if text.isdigit() else None
