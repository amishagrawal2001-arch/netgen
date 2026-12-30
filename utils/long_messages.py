"""A message that names hundreds of streams or devices must fit the screen.

A QMessageBox grows with its text and has no scroll bar: with 200 lines its
buttons are below the edge of the screen. With install() such a message keeps
its beginning and its end, where the question is, and the whole text is under
"Show Details...".
"""
import math

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QMessageBox

_MOST = 26          # lines that a small screen has room for
_WIDTH = 80         # characters after which the box goes on in a new line


def _lines_of(line: str) -> int:
    return max(1, math.ceil(len(line) / _WIDTH))


def shortened(text: str) -> str:
    """The text, without its middle when it is too long."""
    lines = text.split("\n")
    if sum(map(_lines_of, lines)) <= _MOST or Qt.mightBeRichText(text):
        return text
    for n, line in enumerate(lines):        # a, b, c and so on in one line
        if _lines_of(line) > 4:
            begin = line[:3 * _WIDTH]
            begin = begin[:begin.rfind(", ")] if ", " in begin else begin.rstrip()
            left = line[len(begin):].count(", ")
            lines[n] = begin + (f", … and {left} more" if left else " …")
    if sum(map(_lines_of, lines)) > _MOST:
        first, last, room = 0, len(lines), _MOST - 1
        while True:                         # two from the top, one from the end
            more = [_lines_of(lines[i]) for i in (first, first + 1, last - 1) if first <= i < last]
            if sum(more) > room or first + 3 > last:
                break
            room -= sum(more)
            first, last = first + 2, last - 1
        lines[first:last] = [f"… {last - first} more lines …"]
    return "\n".join(lines)


def _with_details(kind: str, icon):
    plain = getattr(QMessageBox, kind)

    def show(*args, **kw):
        text = args[2] if len(args) > 2 else kw.get("text")
        short = shortened(text) if isinstance(text, str) else text
        buttons = args[3] if len(args) > 3 else kw.get("buttons")
        default = args[4] if len(args) > 4 else kw.get("defaultButton")
        if short == text or isinstance(buttons, str) or len(args) > 5:
            return plain(*args, **kw)
        if buttons is None:
            buttons = (QMessageBox.Yes | QMessageBox.No if kind == "question" else QMessageBox.Ok)
        box = QMessageBox(icon, args[1], short, buttons, args[0])
        box.setDetailedText(text)
        if default:
            box.setDefaultButton(default)
        if box.exec_() == -1:
            return QMessageBox.Cancel
        return box.standardButton(box.clickedButton())

    return staticmethod(show)


def install() -> None:
    for kind, icon in (("question", QMessageBox.Question), ("warning", QMessageBox.Warning),
                       ("information", QMessageBox.Information), ("critical", QMessageBox.Critical)):
        if getattr(QMessageBox, kind).__module__ != __name__:
            setattr(QMessageBox, kind, _with_details(kind, icon))
