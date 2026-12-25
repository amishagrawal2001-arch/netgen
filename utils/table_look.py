"""One look for the tables of the main window: the server tree on the left and
the tables in the tabs beside it. A line with the filter, the buttons or the
sub-tabs is above each of them. All these lines, headers and rows have the
heights below, so that the tables start and go on side by side."""

from __future__ import annotations

from PyQt5.QtCore import QSize, Qt
from PyQt5.QtWidgets import QStackedWidget, QTreeView

LINE_HEIGHT = 32        # from the top of the tab to the table
HEADER_HEIGHT = 28
ROW_HEIGHT = 30

_LOOK = """
    QTableView, QTreeView { border: 1px solid #cbd5e1; }
    QHeaderView {
        background-color: #e5e7eb;
        border: none;
        font-size: 12px;
        font-weight: 600;
    }
    QHeaderView::section, QTableCornerButton::section {
        background-color: #e5e7eb;
        color: #1f2937;
        border: none;
        border-right: 1px solid #cbd5e1;
        border-bottom: 1px solid #cbd5e1;
        padding: 0px 4px;
    }
    QHeaderView::section:vertical { font-weight: 400; }
"""


def set_table_look(view, more: str = "") -> None:
    """Give a table or a tree the common header and rows. `more` is what only
    this one has in its style sheet."""
    tree = isinstance(view, QTreeView)
    if tree:
        more += f"QTreeView::item {{ min-height: {ROW_HEIGHT}px; }}"
    else:
        view.verticalHeader().setDefaultSectionSize(ROW_HEIGHT)
    header = view.header() if tree else view.horizontalHeader()
    header.setFixedHeight(HEADER_HEIGHT)
    header.setHighlightSections(False)
    view.setStyleSheet(_LOOK + more)
    if not tree:        # the name of a column is not cut off
        for column in range(header.count()):
            view.setColumnWidth(column, max(
                view.columnWidth(column), header.sectionSizeHint(column)))


def add_line(layout, line) -> None:
    """Put the line above a table into the tab's layout. The table is next."""
    line.setFixedHeight(LINE_HEIGHT - layout.spacing())
    layout.addWidget(line)


class BesideTabs(QStackedWidget):
    """The rest of a line with sub-tabs: what the shown one has there, its
    filter for example."""

    def __init__(self, tabs):
        super().__init__(tabs)
        self._tabs = tabs
        self._lines = {}
        self.setContentsMargins(0, 1, 0, 3)
        tabs.tabBar().setUsesScrollButtons(False)   # the line gives way first
        tabs.setCornerWidget(self, Qt.TopRightCorner)
        tabs.currentChanged.connect(self._show_line)

    def add(self, page, line) -> None:
        self._lines[page] = line
        self.addWidget(line)

    def _show_line(self, *_) -> None:
        line = self._lines.get(self._tabs.currentWidget())
        self.setVisible(line is not None)
        if line is not None:
            self.setCurrentWidget(line)

    def sizeHint(self) -> QSize:
        # All that the tabs leave: QTabWidget asks for this at each change.
        rest = self._tabs.width() - self._tabs.tabBar().sizeHint().width() - 8
        return QSize(max(rest, self.minimumSizeHint().width()), LINE_HEIGHT)
