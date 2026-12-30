"""Windows whose buttons can be reached on a small screen as well."""
from PyQt5.QtCore import QEvent, Qt, QTimer
from PyQt5.QtWidgets import (
    QAbstractSpinBox, QApplication, QComboBox, QFrame, QScrollArea,
    QVBoxLayout, QWidget,
)

from widgets.l2_emulation_tab import _WheelScrolls


class _PageArea(QScrollArea):
    def sizeHint(self):  # noqa: N802 - Qt override
        """The whole page, not only a few rows as in Qt: a pane below the
        area gets lower first when the window is small."""
        return self.widget().sizeHint()

    def focusNextPrevChild(self, forward):  # noqa: N802 - Qt override
        """Qt scrolls to the field that gets the focus: right for the Tab
        key, a jump nobody asked for when a button only got disabled."""
        left = self.focusWidget()
        bar = self.verticalScrollBar()
        place = bar.value()
        moved = super().focusNextPrevChild(forward)
        if left is not None and not left.isEnabled():
            bar.setValue(place)
        return moved

    def show_row(self, row: QWidget) -> None:
        """Show a row that was hidden, and scroll to it."""
        if row.isHidden():
            row.show()
            self._shown = row
            QTimer.singleShot(0, self._to_shown_row)    # when it has its place

    def _to_shown_row(self) -> None:
        self.widget().layout().activate()
        self.ensureWidgetVisible(self._shown, 0, 4)


def wheel_scrolls(area: QScrollArea) -> None:
    """The wheel moves the page and changes no field on its way."""
    for kind in (QAbstractSpinBox, QComboBox):
        wheel_only_scrolls(area, area.widget().findChildren(kind))


def wheel_only_scrolls(owner: QWidget, fields) -> None:
    """Of these fields, none is changed by the wheel before it is clicked."""
    wheel = _WheelScrolls(owner)
    for field in fields:
        field.setFocusPolicy(Qt.StrongFocus)    # not by the wheel
        field.installEventFilter(wheel)


def show_all(window: QWidget) -> None:
    """In showEvent: as large as the texts and fields need, but not larger
    than the screen."""
    # The fields told their new sizes, but the layouts only read that later,
    # and a scroll area never passes it on.
    QApplication.sendPostedEvents(None, QEvent.LayoutRequest)
    for area in window.findChildren(QScrollArea):
        area.updateGeometry()
    layout = window.layout()
    layout.activate()
    screen = QApplication.desktop().availableGeometry(window)
    width = max(window.width(), min(layout.sizeHint().width(), screen.width() - 40))
    need = max(layout.sizeHint().height(), layout.heightForWidth(width)
               if layout.hasHeightForWidth() else 0)
    height = max(window.height(), min(need, screen.height() - 60))
    if (width, height) != (window.width(), window.height()):
        window.resize(width, height)


def in_scroll_area(page: QWidget) -> QScrollArea:
    """The page, to be scrolled when there is not enough room for it."""
    area = _PageArea()
    area.setWidgetResizable(True)
    area.setFocusPolicy(Qt.NoFocus)
    area.setFrameShape(QFrame.NoFrame)
    area.setWidget(page)
    # The colour of what is behind, as without the scroll area.
    page.setAutoFillBackground(False)
    area.viewport().setAutoFillBackground(False)
    wheel_scrolls(area)
    return area


def scroll_body(window: QWidget, keep: int = 1, least_height: int = 400) -> _PageArea:
    """Put the rows of the window into a scroll area, all but the last
    ``keep`` ones: its buttons, and what must always be seen. The window opens
    as high as its rows need it, or as the screen allows."""
    rows = window.layout()
    margins = rows.contentsMargins()
    body = QWidget()
    inner = QVBoxLayout(body)
    inner.setContentsMargins(0, 0, 0, 0)
    inner.setSpacing(rows.spacing())
    while rows.count() > keep:
        stretch = rows.stretch(0)
        row = rows.takeAt(0)
        if row.widget() is not None:
            inner.addWidget(row.widget(), stretch)
        elif row.layout() is not None:
            inner.addLayout(row.layout(), stretch)
        else:
            inner.addItem(row)
    area = in_scroll_area(body)
    rows.insertWidget(0, area)
    for n in range(rows.count()):
        rows.setStretch(n, 0)       # by the height that each one needs

    width = max(window.minimumWidth(),
                body.minimumSizeHint().width() + margins.left() + margins.right()
                + area.verticalScrollBar().sizeHint().width())
    window.setMinimumSize(width, least_height)
    width = max(width, window.width())
    height = max(body.sizeHint().height(), body.heightForWidth(width))
    for n in range(1, rows.count()):
        if not rows.itemAt(n).isEmpty():    # a hidden row
            height += rows.spacing() + rows.itemAt(n).sizeHint().height()
    height += margins.top() + margins.bottom()
    screen = window.screen() or QApplication.primaryScreen()
    room = screen.availableGeometry().height() - 40     # its title
    window.resize(width, max(least_height, min(max(height, window.height()), room)))

    # The rows come after the buttons for the Tab key now, and the window
    # would open with a button that Return presses.
    field = body.nextInFocusChain()
    while not (body.isAncestorOf(field) and field.isEnabled()
               and field.focusPolicy() & Qt.TabFocus):
        field = field.nextInFocusChain()
        if field is body:
            return area
    field.setFocus()
    return area
