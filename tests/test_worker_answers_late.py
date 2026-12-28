"""A finished worker is not freed before the window has its answer."""
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("PyQt5")
ROOT = Path(__file__).resolve().parent.parent

START = """
import gc, os, sys, time
from PyQt5.QtCore import QCoreApplication, QThread, pyqtSignal
app = QCoreApplication(sys.argv)
from utils import qthread_keepalive as keepalive
keepalive._TRIM_THRESHOLD, keepalive._TRIM_AGE_S = 0, 0
got = []

def ask(name):
    class Worker(QThread):              # as many windows have it: a class for each question
        result = pyqtSignal(object, object, bool)
        def run(self): self.result.emit({"name": name}, {"ok": name}, True)
    worker = Worker(); worker.result.connect(take); worker.start(); assert worker.wait(5000)

def take(server, health, ok=True): got.append((server["name"], health["ok"], ok))
def look(seconds=.3):
    end = time.monotonic() + seconds
    while time.monotonic() < end: app.processEvents(); time.sleep(.01)
"""


def run(script):
    done = subprocess.run([sys.executable, "-c", START + script], cwd=ROOT,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, (done.returncode, done.stderr[-1500:])
    return done.stdout.split()


def test_an_answer_that_waited_for_the_window_arrives():
    """The window was held up for more than 30 seconds. By then the worker was
    freed, and the client ended with a segmentation fault."""
    said = run("""
keepalive.install()
for n in range(30): ask(n)              # the window does not look at its events
gc.collect(); look()
print(got == [(n, n, True) for n in range(30)])
""")
    assert said == ["True"]


def test_workers_are_still_let_go():
    said = run("""
keepalive.install()
for n in range(20): ask(n)
look(); ask(20); print(len(got), keepalive.live_count())
""")
    assert said == ["20", "1"]


def test_a_worker_of_another_thread_is_let_go_too():
    """That one has no loop of events in which it could tell its end."""
    said = run("""
import threading
keepalive.install()
def there():
    for n in range(5): ask(n)
thread = threading.Thread(target=there); thread.start(); thread.join()
look(); ask(9); print(keepalive.live_count() <= 2)
""")
    assert said == ["True"]
