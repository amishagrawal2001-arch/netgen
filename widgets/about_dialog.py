"""Install → About Netgen Client…: which version this is, what GitHub has, and
Update and Restart. The work is in utils/client_update.py."""
from __future__ import annotations

import logging
import time

from PyQt5.QtCore import Qt, QThread, QUrl, pyqtSignal
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (
    QApplication, QDialog, QGridLayout, QHBoxLayout, QLabel, QMessageBox,
    QProgressBar, QPushButton, QVBoxLayout,
)

from utils import client_update
from utils.wait_for_worker import run_and_wait

logger = logging.getLogger(__name__)


class _Work(QThread):
    """Runs ``work(self)``. done: (what it returned, why it failed or "")."""
    progress = pyqtSignal(int, int)
    done = pyqtSignal(object, str)

    def __init__(self, work, parent=None):
        super().__init__(parent)
        self._work = work
        self.stopped = False
        self.failed = ""

    def run(self):
        try:
            result, failed = self._work(self), ""
        except client_update.UpdateError as e:
            result, failed = None, str(e)
        except Exception as e:  # noqa: BLE001 - the user has to see it
            logger.exception("[UPDATE] failed")
            result, failed = None, f"{type(e).__name__}: {e}"
        self.failed = failed
        self.done.emit(result, failed)


class AboutDialog(QDialog):
    def __init__(self, owner):
        super().__init__(owner)
        self.setWindowTitle("About Netgen Client")
        self.setMinimumWidth(560)
        self._owner = owner
        self._how = client_update.installed()
        self._newest = None
        self._work = None
        self._commit = ""
        self._threads = []      # Qt aborts when one goes away that still runs

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)
        title = QLabel("Netgen Client")
        font = title.font()
        font.setPointSizeF(font.pointSizeF() * 1.3)
        font.setBold(True)
        title.setFont(font)
        layout.addWidget(title)

        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(1, 1)
        self.version = QLabel(client_update.running_version() or "Not known")
        self.place = QLabel(self._how.text())
        self.on_github = QLabel()
        for row, (name, value) in enumerate((
                ("Version", self.version), ("Installed as", self.place),
                ("On GitHub", self.on_github))):
            grid.addWidget(QLabel(name + ":"), row, 0, Qt.AlignTop)
            value.setTextFormat(Qt.PlainText)
            value.setWordWrap(True)
            value.setTextInteractionFlags(Qt.TextSelectableByMouse)
            grid.addWidget(value, row, 1)
        layout.addLayout(grid)

        self.said = QLabel()
        self.said.setTextFormat(Qt.PlainText)
        self.said.setWordWrap(True)
        layout.addWidget(self.said)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        layout.addWidget(self.bar)
        layout.addStretch(1)

        buttons = QHBoxLayout()
        self.page = QPushButton("What's New")
        self.page.setToolTip("Open the page of this version on GitHub.")
        self.page.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(self._newest.page)))
        self.again = QPushButton("Look Again")
        self.again.clicked.connect(self.look)
        self.close_button = QPushButton("Close")
        self.close_button.clicked.connect(self.reject)
        self.update_button = QPushButton("Update and Restart")
        self.update_button.setToolTip(
            "Get the newest client from GitHub, close this one and start the new one.")
        self.update_button.clicked.connect(self.update_client)
        buttons.addWidget(self.page)
        buttons.addStretch(1)
        for button in (self.again, self.close_button, self.update_button):
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self.look()

    # ------------------------------------------------------------- what is new

    def look(self):
        self._newest = None
        self.said.clear()
        self.on_github.setText("Looking…")
        self._begin(self._see, self._looked)

    def _see(self, _work):
        self._commit = self._how.commit()
        return self._how.look()

    def _looked(self, newest, failed):
        self._newest = newest
        self.version.setText("\n".join(filter(None, (
            client_update.running_version() or "Not known", self._commit))))
        self.on_github.setText(newest.there if newest else failed)
        if newest:
            lines = [f"{newest.text} GitHub was asked at {time.strftime('%H:%M')}."]
            lines += [f"•  {change}" for change in newest.changes]
            if newest.newer:
                lines += ["", "The servers are not changed. Upgrade them with Install → "
                          "Install / Upgrade Server…, so that they fit this client."]
            self.said.setText("\n".join(lines))
        self._show_state()

    # ----------------------------------------------------------------- update

    def update_client(self):
        newest = self._newest
        self.said.setText("Getting the new version. This client is not changed yet.")
        self._begin(
            lambda work: self._how.prepare(newest, work.progress.emit, lambda: work.stopped),
            self._prepared)

    def _prepared(self, package, failed):
        self._show_state()
        if failed:
            self._say(f"Not updated. {failed}")
            return
        client_update.wanted = client_update.Update(self._how, self._newest, package)
        self._say("The new version is ready. The client closes, and the new one starts.")
        # It asks about unsaved work, and stops the flows of its windows.
        self._owner.close()
        if client_update.wanted is None:
            self._say("Not updated: the client was not closed.")

    # ---------------------------------------------------------------- the work

    def _begin(self, work, then):
        self._work = thread = _Work(work)
        self._threads.append(thread)
        thread.progress.connect(self._show_progress)

        def done(result, failed):
            if self._work is not thread:        # the window was closed meanwhile
                if result and not isinstance(result, client_update.Newest):
                    self._how.forget(result)
                return
            self._work = None
            then(result, failed)
        thread.done.connect(done)
        self.bar.setRange(0, 0)
        self._show_state()
        thread.start()

    def _show_progress(self, done, size):
        # Checking and unpacking come after the last byte.
        self.bar.setRange(0, 0 if done >= size else size // 1024)
        self.bar.setValue(done // 1024)

    def _show_state(self):
        busy, newest = self._work is not None, self._newest
        self.bar.setVisible(busy)
        self.again.setEnabled(not busy)
        self.update_button.setEnabled(bool(not busy and newest and newest.newer))
        self.update_button.setDefault(self.update_button.isEnabled())
        self.page.setVisible(bool(newest and newest.page))
        self._show_said()

    def _say(self, text):
        self.said.setText(text)
        self._show_said()

    def _show_said(self):
        self.said.setVisible(bool(self.said.text()))
        self.layout().activate()
        self.resize(self.width(), max(self.height(), self.layout().heightForWidth(self.width())))

    def stop(self, wait=0):
        """The window or the client is closed. ``wait``: ms, to clean up."""
        thread, self._work = self._work, None
        if thread is not None:
            thread.stopped = True
            thread.wait(wait)

    def reject(self):
        self.stop()
        super().reject()


def update_and_restart(update):
    """The client has closed: install the new one and start it. When that does
    not work, the former one starts again."""
    for window in QApplication.topLevelWidgets():
        window.hide()
    window = QDialog(None, Qt.Window | Qt.CustomizeWindowHint | Qt.WindowTitleHint)
    window.setWindowTitle("Netgen Client")
    window.reject = lambda: None            # Esc
    layout = QVBoxLayout(window)
    layout.setContentsMargins(24, 20, 24, 20)
    version = update.newest.version
    layout.addWidget(QLabel(f"Installing {f'version {version}' if version else 'the new version'}. "
                            "The client starts again by itself."))
    bar = QProgressBar()
    bar.setRange(0, 0)
    bar.setTextVisible(False)
    layout.addWidget(bar)
    window.show()

    work = _Work(lambda _work: update.install())
    run_and_wait(work)
    window.hide()
    client_update.wanted = None
    if work.failed:
        QMessageBox.warning(
            None, "Netgen Client", f"The client was not updated. {work.failed}\n\n"
            "The former version starts again.")
    update.how.start()
