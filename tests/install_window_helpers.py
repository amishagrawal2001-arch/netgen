"""Runs a piece of code against the real install window, offscreen.

In a process of its own: building Qt dialogs inside pytest aborts on macOS.
Nothing here reaches the network, and no box waits for an answer: the code
answers them itself.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

PRELUDE = r"""
import os, sys, time
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
sys.path.insert(0, %r)
from PyQt5.QtCore import QCoreApplication, QEvent, QPoint, Qt
from PyQt5.QtGui import QColor, QPalette, QTextCursor
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QDialog, QMessageBox, QPlainTextEdit, QWidget
app = QApplication(sys.argv)
import widgets.add_tgen_dialog
widgets.add_tgen_dialog._load_history = lambda: []
import widgets.install_server_dialog as isd
from utils import server_release

def _offline(*a, **k):
    raise server_release.GitHubUnreachable()
real_download = server_release.download
server_release.fetch_latest = server_release.fetch_latest_wheel = _offline
server_release.download = _offline

def pump(times=4):
    for _ in range(times):
        app.processEvents()

def until(what, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        if what():
            return
        time.sleep(0.005)
    raise AssertionError('waited in vain')

def open_window(**kw):
    dlg = isd.InstallServerDialog(default_server_url='http://srv:5050', **kw)
    dlg.show()
    dlg.tabs.setCurrentIndex(1)
    pump()
    return dlg
""" % str(REPO)


# The main window, as far as the install window is concerned.
CLIENT = r"""
from PyQt5.QtCore import QTimer
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QMainWindow, QPushButton
import traffic_client.main as tm
Real = tm.TrafficGeneratorClient

class Client(QMainWindow):
    # The client's own code for this window and for quitting, without
    # everything else the client does when it starts.
    show_install_server_dialog = Real.show_install_server_dialog
    _show_install_state = getattr(Real, '_show_install_state', None)
    closeEvent = Real.closeEvent
    _ask_about_unsaved = Real._ask_about_unsaved
    end_blast_flows_to_quit = lambda self: True     # there is none
    _has_unsaved_work = Real._has_unsaved_work
    server_url = 'http://srv:5050'
    _is_closing = _has_unsaved_edits = False
    server_retry_worker = health_check_worker = connection_manager = devices_tab = None
    quits = 0
    def _save_window_layout(self): pass
    def save_session(self, **k): return True, ''
    def _schedule_force_quit(self): self.quits += 1

main = Client()
hits = []
button = QPushButton('work', main); button.clicked.connect(lambda: hits.append(1))
main.setCentralWidget(button)
main.show()
"""


def run(body: str, prelude: str = "") -> str:
    proc = subprocess.run(
        [sys.executable, "-B", "-c", PRELUDE + prelude + body + "\nprint('OK')\n"],
        capture_output=True, text=True, timeout=110)
    assert proc.returncode == 0 and proc.stdout.rstrip().endswith("OK"), (
        f"exit {proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}")
    return proc.stdout
