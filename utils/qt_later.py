"""QTimer.singleShot for work that belongs to a window."""
from PyQt5 import sip
from PyQt5.QtCore import QTimer


def later(ms: int, window, work) -> None:
    """work() in so many milliseconds, unless the window is gone by then:
    it would use tables that are deleted."""
    def run():
        if not (isinstance(window, sip.wrapper) and sip.isdeleted(window)):
            work()
    QTimer.singleShot(ms, run)
