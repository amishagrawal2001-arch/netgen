"""Waits that lie in each other all come back."""
import threading
import time

import pytest

pytest.importorskip("PyQt5")
from PyQt5.QtCore import QThread, QTimer  # noqa: E402

from utils.wait_for_worker import run_and_wait  # noqa: E402


class Request(QThread):
    def __init__(self, seconds):
        super().__init__()
        self.seconds, self.answer = seconds, None

    def run(self):
        time.sleep(self.seconds)
        self.answer = sum(range(200_000))       # Python has to run here while the window waits


@pytest.fixture
def app():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_nine_stops_inside_one_start(app):
    """The first one ends long before the others that lie in it."""
    kept, done = [], []

    def ask(name, seconds):
        one = Request(seconds)
        kept.append(one)
        run_and_wait(one)
        app.processEvents()                     # this took the quit of the outer waits on a Mac
        done.append((name, one.answer is not None))
    for n in range(9):
        QTimer.singleShot(20 + 15 * n, lambda n=n: ask(n, .3 - .02 * n))
    began = time.monotonic()
    ask("start", .05)
    assert time.monotonic() - began < 2
    assert done[-1] == ("start", True) and len(done) == 10 and all(ok for _, ok in done)


def test_the_window_goes_on_working(app):
    ticks, timer = [], QTimer()
    timer.timeout.connect(lambda: ticks.append(threading.current_thread() is threading.main_thread()))
    timer.start(10)
    run_and_wait(Request(.3))
    timer.stop()
    assert len(ticks) > 10 and all(ticks)


def test_no_other_wait_is_left():
    """`loop.exec_()` in the client's own code is the wait that got lost."""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    left = [p.name for d in ("traffic_client", "widgets", "utils") for p in (root / d).rglob("*.py")
            if "loop.exec_()" in p.read_text() and p.name != "wait_for_worker.py"]
    assert left == []
