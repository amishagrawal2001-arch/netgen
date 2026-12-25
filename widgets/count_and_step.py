"""Count and step of an address or a port in Add and Edit Stream."""
from PyQt5.QtCore import pyqtSignal
from PyQt5.QtWidgets import QHBoxLayout, QLabel, QWidget


class CountAndStep(QWidget):
    """Count [ ] Step [ ], seen only while the address counts up or down. Its
    room stays, so that the fields of all rows are below each other."""
    switched = pyqtSignal(bool)

    def __init__(self, count, step, what, at_first=lambda: 100):
        """``at_first()``: the count when it is switched on. One address does
        not count up."""
        super().__init__()
        self._at_first = at_first
        self._count, self._step = count, step
        self._last = ""     # the count from before it was switched off
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        for text, field, tip in (
                ("Count", count, f"How many {what} there are, one in each frame."),
                ("Step", step, "The distance from one to the next.")):
            label = QLabel(text)
            label.setBuddy(field)
            label.setToolTip(tip)
            field.setToolTip(tip)
            field.setFixedWidth(76)
            row.addWidget(label)
            row.addWidget(field)
        policy = self.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.setSizePolicy(policy)
        self._show(False)

    def _show(self, on):
        self._on = on
        self._count.setEnabled(on)
        self._step.setEnabled(on)
        self.setVisible(on)

    def switch(self, on):
        """The count decides on the server, so it is 1 while it is off. A
        stream may have another one there."""
        count = self._count.text()
        if on and not self._on:
            self._count.setText(self._last or (count if count != "1" else str(self._at_first())))
        elif not on and (self._on or count != "1"):
            self._last = count
            self._count.setText("1")
        self._show(on)
        self.switched.emit(on)

    def forget(self):
        """The fields got the values of a stream."""
        self._last = ""
