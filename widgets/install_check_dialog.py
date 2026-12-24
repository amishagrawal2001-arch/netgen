"""The one question before a fresh install starts: what is on the server,
what is missing, and what is going to be done."""
from __future__ import annotations

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QPalette
from PyQt5.QtWidgets import (
    QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton, QVBoxLayout,
)

from utils import server_probe as sp
from utils.install_log import SUCCESS, WARNING
from widgets.install_log_view import LEVEL_COLORS

INSTALL, DPDK_ONLY, CANCEL = "install", "dpdk", "cancel"
DPDK_ONLY_TEXT = "Only install DPDK"


class InstallCheckDialog(QDialog):
    """``choice`` holds the answer once it is closed. Closing it any other
    way than with a button means CANCEL."""

    def __init__(self, plan: sp.Plan, checks: list, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Check before installing")
        # Only the install window waits for the answer, not the main window.
        self.setWindowModality(Qt.WindowModal)
        self.choice = CANCEL
        dark = self.palette().color(QPalette.Window).lightness() < 128
        self._colors = {level: pair[dark] for level, pair in LEVEL_COLORS.items()}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)
        title = QLabel(plan.title)
        title.setWordWrap(True)
        font = title.font()
        font.setPointSizeF(font.pointSizeF() * 1.2)
        font.setBold(True)
        title.setFont(font)
        layout.addWidget(title)

        layout.addWidget(self._heading("On the server now"))
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(5)
        grid.setColumnStretch(2, 1)
        for row, check in enumerate(checks):
            mark = QLabel(sp.MARKS[check.mark])
            color = {sp.OK: self._colors[SUCCESS],
                     sp.WARN: self._colors[WARNING]}.get(check.mark)
            if color:
                mark.setStyleSheet(f"color:{color}; font-weight:bold;")
            for column, label in enumerate((mark, QLabel(check.name), QLabel(check.text))):
                label.setTextFormat(Qt.PlainText)
                label.setWordWrap(column == 2)
                label.setAlignment(Qt.AlignLeft | Qt.AlignTop)
                grid.addWidget(label, row, column)
        layout.addLayout(grid)

        line = QFrame()
        line.setFrameShape(QFrame.HLine)
        line.setFrameShadow(QFrame.Sunken)
        layout.addWidget(line)

        if plan.offer_dpdk_only:
            # Two ways to go on: say for each button what it does.
            layout.addWidget(self._heading(f"\"{DPDK_ONLY_TEXT}\" does this"))
            layout.addLayout(self._lines([sp.ONLY_DPDK_STEP]))
            layout.addWidget(self._heading(f"\"{plan.action}\" does this"))
        else:
            layout.addWidget(self._heading("What will be done"))
        layout.addLayout(self._lines(plan.steps, plan.warnings))

        layout.addStretch(1)
        row = QHBoxLayout()
        row.addStretch(1)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self.reject)
        row.addWidget(self.cancel_btn)
        self.dpdk_btn = None
        if plan.offer_dpdk_only:
            self.dpdk_btn = QPushButton(DPDK_ONLY_TEXT)
            self.dpdk_btn.clicked.connect(lambda: self._choose(DPDK_ONLY))
            row.addWidget(self.dpdk_btn)
        self.install_btn = QPushButton(plan.action)
        self.install_btn.clicked.connect(lambda: self._choose(INSTALL))
        row.addWidget(self.install_btn)
        layout.addLayout(row)

        default = (self.cancel_btn if plan.default_cancel
                   else self.dpdk_btn or self.install_btn)
        for button in (self.cancel_btn, self.dpdk_btn, self.install_btn):
            if button is not None:
                button.setAutoDefault(button is default)
                button.setDefault(button is default)
        default.setFocus()
        self._fit(640)

    def _heading(self, text: str) -> QLabel:
        label = QLabel(text)
        font = label.font()
        font.setBold(True)
        label.setFont(font)
        return label

    def _lines(self, steps: list, warnings: list = ()) -> QGridLayout:
        """One row each, so that a second line starts under the first."""
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(6)
        grid.setColumnStretch(1, 1)
        rows = [("•", text, "") for text in steps]
        rows += [("!", text, self._colors[WARNING]) for text in warnings]
        for row, (mark, text, color) in enumerate(rows):
            for column, label in enumerate((QLabel(mark), QLabel(text))):
                label.setTextFormat(Qt.PlainText)
                label.setWordWrap(column == 1)
                label.setAlignment(Qt.AlignLeft | Qt.AlignTop)
                if color:
                    label.setStyleSheet(f"color:{color};")
                grid.addWidget(label, row, column)
        return grid

    def _fit(self, width: int) -> None:
        """As high as the wrapped lines need at this width. What the layout
        asks for by itself is meant for a much narrower box."""
        self.setMinimumWidth(width)
        self.resize(width, self.layout().totalHeightForWidth(width))

    def _choose(self, choice: str) -> None:
        self.choice = choice
        self.accept()
