"""Work that a window puts off by some milliseconds is dropped when the
window is gone by then. The Devices and VXLAN tables of a closed window were
filled after they had been deleted."""
from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5 import sip
from PyQt5.QtWidgets import QApplication, QWidget

from utils.qt_later import later


def test_only_while_the_window_is_there():
    app = QApplication.instance() or QApplication([])
    stays, goes, done = QWidget(), QWidget(), []
    later(10, stays, lambda: done.append("stays"))
    later(10, goes, lambda: done.append("goes"))
    later(10, object(), lambda: done.append("no window at all"))
    sip.delete(goes)
    end = time.time() + 5
    while len(done) < 2 and time.time() < end:
        app.processEvents()
        time.sleep(0.005)
    app.processEvents()
    assert done == ["stays", "no window at all"]
