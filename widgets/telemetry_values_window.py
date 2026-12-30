"""What a switch sent last: its ports, its neighbours and its queues, and all
of it by the names in the database."""
from __future__ import annotations

import html
import time
from typing import Any, List, Optional, Sequence, Tuple

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (
    QAbstractItemView, QCheckBox, QDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QPushButton,
    QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget)

from utils import telemetry_client as tc
from utils.devices_tab_background import in_background
from widgets.dpdk_cards import color
from widgets.l2_emulation_tab import FilterOverlay, StatusLine

RIGHT = Qt.AlignRight | Qt.AlignVCenter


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
        header.setSectionResizeMode(stretch, QHeaderView.Stretch)
        header.setSortIndicator(-1, Qt.AscendingOrder)
        self.table.setSortingEnabled(True)
        self.empty = FilterOverlay(self.table, empty)
        self.words: List[str] = []
        self.shown: List[bool] = []     # by the number of the line
        self.layout_ = QVBoxLayout(self)
        self.layout_.setContentsMargins(6, 6, 6, 6)
        self.layout_.addWidget(self.table, 1)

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


class ValuesWindow(QDialog):
    def __init__(self, window, server: str, switch_id: str, name: str, note: str = ""):
        """`note`: what the switch does not send"""
        super().__init__(window)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle(f"Latest Values: {name}")
        self.server, self.switch_id, self.note = server, switch_id, note
        self._asking, self._said, self._now = False, None, None

        self.summary = QLabel("Asking the server…")
        self.summary.setWordWrap(True)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Filter: a port, a neighbour…")
        self.filter.setClearButtonEnabled(True)
        self.filter.textChanged.connect(self._apply_filter)
        self.all_ports = QCheckBox("Also ports that are down")
        self.all_ports.toggled.connect(self._fill)

        self.ports = Page([("Port", 104), ("State", 76), ("Speed", 62), ("Connected to", 200),
                           ("In", 152), ("Out", 152), ("Packets/s in", 108), ("Packets/s out", 114),
                           ("Drops", 176), ("Errors", 84)], 3, "Asking the server…")
        self.details = QLabel()
        self.details.setTextFormat(Qt.RichText)
        self.details.setTextInteractionFlags(Qt.TextSelectableByMouse)
        # The room of its four lines from the start: the table must not jump.
        self.details.setMinimumHeight(4 * self.fontMetrics().height() + 14)
        self.details.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.ports.layout_.addWidget(self.details)
        self.ports.table.itemSelectionChanged.connect(self._show_details)
        self.neighbors = Page([("Protocol", 110), ("Neighbour", 320), ("State", 120)], 1, "")
        self.queues = Page([("Port", 120), ("Queue", 70), ("Out", 130), ("Packets/s out", 110),
                            ("Drops", 180), ("ECN marked", 130), ("Waiting", 110)], 0, "")
        self.everything = Page([("What", 210), ("Where", 260), ("Value", 200), ("Per second", 90),
                                ("Name in the database", 260)], 4, "The switch has sent nothing yet.")
        self.not_zero = QCheckBox("Hide zeros")
        self.not_zero.toggled.connect(self._fill)
        self.everything.layout_.insertWidget(0, self.not_zero)
        self.tabs = QTabWidget()
        for page, title in ((self.ports, "Ports"), (self.neighbors, "Neighbours"),
                            (self.queues, "Queues"), (self.everything, "All Values")):
            self.tabs.addTab(page, title)
        self.tabs.currentChanged.connect(lambda _n: self.all_ports.setVisible(
            self.tabs.currentWidget() is self.ports))

        self.status = StatusLine()
        close = QPushButton("Close")
        close.setAutoDefault(False)
        close.clicked.connect(self.reject)
        top, bottom = QHBoxLayout(), QHBoxLayout()
        top.addWidget(self.filter, 1)
        top.addWidget(self.all_ports)
        bottom.addWidget(self.status, 1)
        bottom.addWidget(close)
        layout = QVBoxLayout(self)
        layout.addWidget(self.summary)
        layout.addLayout(top)
        layout.addWidget(self.tabs, 1)
        layout.addLayout(bottom)
        screen = window.screen().availableGeometry()
        self.resize(min(1240, screen.width() - 40), min(640, screen.height() - 80))
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.refresh)
        self._timer.start(5000)
        self._show_details()
        self.refresh()

    # ------------------------------------------------------------- to ask

    def refresh(self) -> None:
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
        self._said, self._now = answer.data, tc.overview(answer.data)
        self.ports.empty.set_message("The switch has sent nothing about its ports yet.")
        self._fill()
        self.status.setText(f"Read at {time.strftime('%H:%M:%S')}, and again every 5 seconds")

    # ------------------------------------------------------------ to show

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
            counted(p.drops, p.more_drops), counted(p.errors, p.more_errors)]) for p in now.ports])
        self.neighbors.fill([(f"{n.protocol} {n.neighbor}", True, [
            Cell(n.protocol), Cell(n.neighbor, tc.natural(n.neighbor)),
            Cell("● Up", 1, "ok") if n.up else Cell("■ Down", 0, "bad")]) for n in now.neighbors])
        self.queues.fill([(f"{q.port} {q.queue}", True, [
            Cell(q.port, tc.natural(f"{q.port} {q.queue}")), number(_int(q.queue), q.queue),
            rate(q.out_bits, None), number(q.out_packets, tc.scaled(q.out_packets, "")),
            counted(q.drops, q.more_drops), number(q.marked, tc.number_text(q.marked)),
            number(q.used, tc.scaled(q.used, "B"))]) for q in now.queues])
        rows = tc.value_rows(self._said)
        self.everything.fill([(
            f"{row[4]} {row[1]}", not (self.not_zero.isChecked() and row[2].split(" ")[0] == "0"), [
                Cell(row[0]), Cell(row[1], tc.natural(row[1])), Cell(row[2], right=True),
                Cell(row[3], right=True), Cell(row[4])]) for row in rows])
        for page, title, count in ((self.neighbors, "Neighbours", len(now.neighbors)),
                                   (self.queues, "Queues", len(now.queues))):
            at = self.tabs.indexOf(page)
            self.tabs.setTabText(at, f"{title} ({count})")
            self.tabs.setTabVisible(at, bool(count))
        self._show_details()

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
                                 "counters.</span>")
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
