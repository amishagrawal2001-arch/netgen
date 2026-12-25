"""An unexpected error in the client must not end it.

PyQt ends the whole program when a click handler or a timer raises, unless
sys.excepthook has been replaced. One small mistake then cost all the work
that was not saved yet. With install() such an error is written down, the
status bar says so, and the client goes on.
"""

import logging
import os
import sys
import threading
import time
import traceback

logger = logging.getLogger(__name__)

_LOG_NAME = "client_errors.log"
_LOG_MOST = 1_000_000           # bytes; then the file begins again
_counts = {}                    # place of the error -> how often


def log_path() -> str:
    from utils.path_utils import get_logs_directory
    return os.path.join(get_logs_directory(), _LOG_NAME)


def _write(text: str) -> str:
    """Add the text to the log file; its path, or "" when that failed."""
    try:
        path = log_path()
        mode = "a"
        if os.path.exists(path) and os.path.getsize(path) > _LOG_MOST:
            mode = "w"
        with open(path, mode, encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S  ") + text + "\n")
        return path
    except Exception:
        return ""


def _tell(path: str) -> None:
    """One line in the status bar. No window: an error in a timer would open
    one after the other."""
    from PyQt5.QtCore import QThread
    from PyQt5.QtWidgets import QApplication, QMainWindow
    app = QApplication.instance()
    if app is None or QThread.currentThread() is not app.thread():
        return
    text = "Something went wrong in the client; it goes on. "
    text += (f"Details: {path}" if path else "Details are in the terminal.")
    for window in app.topLevelWidgets():
        if isinstance(window, QMainWindow) and window.isVisible():
            window.statusBar().showMessage(text, 15000)


def _hook(kind, value, tb) -> None:
    if issubclass(kind, SystemExit):        # a thread that ends itself
        return
    if issubclass(kind, KeyboardInterrupt):
        sys.__excepthook__(kind, value, tb)
        return
    try:
        last = traceback.extract_tb(tb)[-1:] or [None]
        where = (kind.__name__, last[0] and (last[0].filename, last[0].lineno))
        n = _counts[where] = _counts.get(where, 0) + 1
        # An error that comes with every tick of a timer: 1, 10, 100, ...
        if n > 1 and str(n).strip("0") != "1":
            return
        text = "".join(traceback.format_exception(kind, value, tb))
        if n > 1:
            text = f"(for the {n}th time) " + text
        logger.error("unexpected error, the client goes on:\n%s", text)
        _tell(_write(text))
    except Exception:
        sys.__excepthook__(kind, value, tb)


def install() -> None:
    sys.excepthook = _hook
    threading.excepthook = lambda a: _hook(
        a.exc_type, a.exc_value, a.exc_traceback)
