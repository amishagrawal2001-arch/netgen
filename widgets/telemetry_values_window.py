"""Everything that a switch sent last, and how fast its counters rise."""
import time

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtWidgets import (
    QAbstractItemView, QCheckBox, QDialog, QHBoxLayout, QHeaderView, QLineEdit, QPushButton,
    QTableWidget, QTableWidgetItem, QVBoxLayout)

from utils import telemetry_client as tc
from utils.devices_tab_background import in_background
from widgets.l2_emulation_tab import FilterOverlay, StatusLine

COLUMNS = ("What", "Where", "Value", "Per second", "Name in the database")


class ValuesWindow(QDialog):
    def __init__(self, window, server: str, switch_id: str, name: str):
        super().__init__(window)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle(f"Latest Values: {name}")
        self.server, self.switch_id = server, switch_id
        self._asking, self._rows = False, []

        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Filter: port, queue, drops…")
        self.filter.setClearButtonEnabled(True)
        self.filter.textChanged.connect(self._apply_filter)
        self.not_zero = QCheckBox("Hide zeros")
        self.not_zero.toggled.connect(self._apply_filter)
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        header = self.table.horizontalHeader()
        for column, width in enumerate((200, 220, 160, 100, 260)):
            self.table.setColumnWidth(column, width)
        header.setSectionResizeMode(len(COLUMNS) - 1, QHeaderView.Stretch)
        for column in (2, 3):
            self.table.horizontalHeaderItem(column).setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self._empty = FilterOverlay(self.table, "Asking the server…")
        self.status = StatusLine()
        close = QPushButton("Close")
        close.setAutoDefault(False)
        close.clicked.connect(self.reject)
        top, bottom = QHBoxLayout(), QHBoxLayout()
        top.addWidget(self.filter, 1)
        top.addWidget(self.not_zero)
        bottom.addWidget(self.status, 1)
        bottom.addWidget(close)
        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(self.table, 1)
        layout.addLayout(bottom)
        screen = window.screen().availableGeometry()
        self.resize(min(1060, screen.width() - 40), min(620, screen.height() - 80))
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.refresh)
        self._timer.start(5000)
        self.refresh()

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
            self._empty.set_message(tc.sentence(why))
            self.status.setText(tc.sentence(why) + (" The table is from before." if self._rows else ""))
            return
        self._empty.set_message("The switch has sent nothing yet.")
        self._show(tc.value_rows(answer.data))
        self.status.setText(f"{len(self._rows):,} values, read at {time.strftime('%H:%M:%S')}")

    def _show(self, rows) -> None:
        self._rows = rows
        self.table.setUpdatesEnabled(False)
        if self.table.rowCount() != len(rows):
            self.table.setRowCount(len(rows))
        for number, row in enumerate(rows):
            for column, text in enumerate(row):
                item = self.table.item(number, column)
                if item is None:
                    item = QTableWidgetItem()
                    if column in (2, 3):
                        item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    self.table.setItem(number, column, item)
                if item.text() != text:
                    item.setText(text)
                    item.setToolTip(text)
        self.table.setUpdatesEnabled(True)
        self._apply_filter()

    def _apply_filter(self, *_args) -> None:
        words = self.filter.text().lower().split()
        for number, row in enumerate(self._rows):
            text = " ".join(row).lower()
            zero = self.not_zero.isChecked() and row[2].split(" ")[0] == "0"
            self.table.setRowHidden(number, zero or not all(w in text for w in words))
        self._empty.refresh()
