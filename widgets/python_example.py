"""Help → API Guide… → Save Python Example…: a program that uses the API at
once. It is the file of resources/examples, as it is."""
import os
import shlex
import shutil
import sys

from PyQt5.QtCore import QStandardPaths, Qt
from PyQt5.QtGui import QFontDatabase
from PyQt5.QtWidgets import (
    QApplication, QDialog, QDialogButtonBox, QFileDialog, QLabel, QLineEdit, QMessageBox, QVBoxLayout,
)

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "resources", "examples", "netgen_example.py")


def command(path, server, windows=sys.platform == "win32"):
    """What the user types to start it"""
    return f'py "{path}" {server}' if windows else f"python3 {shlex.quote(path)} {shlex.quote(server)}"


def server_of(window):
    """The address of a server of the client, for the command. The first one
    that answers."""
    servers = [s for s in getattr(window, "server_interfaces", None) or () if s.get("address")]
    servers.sort(key=lambda s: not s.get("online"))
    return servers[0]["address"].rstrip("/") if servers else "http://tgen-1:5050"


def save_example(parent, window=None):
    """Ask where, save it there, and say how it is started"""
    folder = QStandardPaths.writableLocation(QStandardPaths.DownloadLocation) or os.path.expanduser("~")
    path = QFileDialog.getSaveFileName(
        parent, "Save Python Example", os.path.join(folder, os.path.basename(SCRIPT)), "Python Files (*.py)")[0]
    if not path:
        return
    try:
        shutil.copyfile(SCRIPT, path)
    except OSError as exc:
        QMessageBox.warning(parent, "Not Saved", f"The example could not be saved to {path}.\n\n"
                                                 f"{exc.strerror or exc}")
        return
    Saved(parent, path, command(os.path.normpath(path), server_of(window))).exec_()


class Saved(QDialog):
    """How the example is started, with the command to copy"""

    def __init__(self, parent, path, line):
        super().__init__(parent)
        self.setWindowTitle("Python Example Saved")
        self.setMinimumWidth(620)
        rows = QVBoxLayout(self)
        rows.addWidget(self._text(f"Saved to {path}\n\nType this in a terminal to see the ports of the server. "
                                  "It changes nothing there:"))
        self.line = QLineEdit(line)
        self.line.setReadOnly(True)
        self.line.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.line.setCursorPosition(0)
        rows.addWidget(self.line)
        rows.addWidget(self._text("To send packets and count what arrives, add this, with two ports of the list:"))
        more = QLineEdit("--send PORT --receive PORT")
        more.setReadOnly(True)
        more.setFont(self.line.font())
        rows.addWidget(more)
        rows.addWidget(self._text("It needs Python 3.8 or newer and nothing else."))
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        self.copy = buttons.addButton("Copy Command", QDialogButtonBox.ActionRole)
        self.copy.clicked.connect(self._copy)
        buttons.rejected.connect(self.reject)
        rows.addWidget(buttons)

    @staticmethod
    def _text(text):
        label = QLabel(text)
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(True)
        return label

    def _copy(self):
        QApplication.clipboard().setText(self.line.text())
        self.copy.setText("Copied")
