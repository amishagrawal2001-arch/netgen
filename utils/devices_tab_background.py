"""Slow work beside the window, for the Devices tab, the tabs of its protocols
and their dialogs: the window stays usable while a server is asked.
"""
import logging
import threading

from PyQt5 import sip
from PyQt5.QtCore import QThread, pyqtSignal
from PyQt5.QtWidgets import QDialog

from utils.qthread_keepalive import keep

logger = logging.getLogger(__name__)


class _Worker(QThread):
    answered = pyqtSignal(object, object)       # what work() returned, or its exception

    def __init__(self, work):
        super().__init__()
        self._work = work

    def run(self):
        answer, error = None, None
        try:
            answer = self._work()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[BACKGROUND] {exc.__class__.__name__}: {exc}")
            error = exc
        self.answered.emit(answer, error)


_running = []


def in_background(window, work, then, doing="", closed=None):
    """work() runs in a thread, then ``then(answer, error)`` in the window's
    thread. If `window` (the Devices tab or a dialog) was closed meanwhile,
    ``closed(answer, error)`` instead: it must not touch the window.
    `doing` is shown in the status bar until then."""
    worker, gone = keep(_Worker(work)), []
    if isinstance(window, QDialog):
        window.finished.connect(lambda _result: gone.append(True))
    main_window = getattr(window, "main_window", None)
    if doing:
        tell(window, doing, 0)

    def answered(answer, error):
        _running.remove(worker)
        if doing:
            _forget(window, doing)
        if gone or sip.isdeleted(window) or getattr(main_window, "_is_closing", False):
            if closed is not None:
                closed(answer, error)
            return
        then(answer, error)

    worker.answered.connect(answered)
    _running.append(worker)
    worker.start()
    return worker


def busy():
    """Whether something that in_background() started has no answer yet."""
    return bool(_running)


def _status_bar(widget):
    while widget is not None and not sip.isdeleted(widget):
        if callable(getattr(widget, "statusBar", None)):
            return widget.statusBar()
        widget = getattr(widget, "main_window", None) or widget.parent()
    return None


def tell(widget, text, milliseconds=8000):
    """A line in the status bar of the window that `widget` belongs to."""
    bar = _status_bar(widget)
    if bar is not None:
        bar.showMessage(text, milliseconds)


def _forget(widget, text):
    bar = _status_bar(widget)
    if bar is not None and bar.currentMessage() == text:
        bar.clearMessage()
