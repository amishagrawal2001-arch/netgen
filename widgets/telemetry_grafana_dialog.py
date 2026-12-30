"""How to use the user's own Grafana with the collector: address, login, the
steps, and a ready-made dashboard as a file."""
import os

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QApplication, QDialog, QFileDialog, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QPushButton, QVBoxLayout)

from utils import telemetry_dashboard
from widgets.scroll_body import show_all

STEPS = (
    "In Grafana, open <b>Connections → Data sources → Add data source</b> and choose "
    "<b>Prometheus</b>.",
    "Copy the address below into <b>Prometheus server URL</b>.",
    "Under <b>Authentication</b> choose <b>Basic authentication</b>, and copy the user name and "
    "the password.",
    "Press <b>Save &amp; test</b>. Grafana says that it can query the Prometheus API.",
    "Save the dashboard file below. In Grafana open <b>Dashboards → New → Import</b>, choose the "
    "file, and then the data source at the top of the dashboard.",
)


class GrafanaDialog(QDialog):
    def __init__(self, window, address: str, login: dict):
        super().__init__(window)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle("Set Up Grafana")
        self.setMinimumWidth(620)
        steps = QLabel("<ol style='margin-left:-18px;'>" + "".join(
            f"<li style='margin-bottom:6px;'>{s}</li>" for s in STEPS) + "</ol>")
        steps.setWordWrap(True)
        grid = QGridLayout()
        self.fields = {}
        for row, (name, value) in enumerate((("Address", address), ("User name", login["user"]),
                                             ("Password", login["password"]))):
            field = self.fields[name] = QLineEdit(value)
            field.setReadOnly(True)
            copy = QPushButton("Copy")
            copy.setAutoDefault(False)
            copy.clicked.connect(lambda _c=False, f=field: QApplication.clipboard().setText(f.text()))
            grid.addWidget(QLabel(f"{name}:"), row, 0, Qt.AlignRight)
            grid.addWidget(field, row, 1)
            grid.addWidget(copy, row, 2)
        note = QLabel("The computer that runs Grafana has to reach this address. The same login "
                      "works for scripts: GET /api/v1/query?query=…")
        note.setWordWrap(True)
        note.setStyleSheet("color: #64748b;")
        self.save_button = QPushButton("Save Dashboard File…")
        self.save_button.setDefault(True)
        self.save_button.clicked.connect(self.save)
        close = QPushButton("Close")
        close.setAutoDefault(False)
        close.clicked.connect(self.reject)
        line = QHBoxLayout()
        line.addWidget(self.save_button)
        line.addStretch(1)
        line.addWidget(close)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.addWidget(steps)
        layout.addLayout(grid)
        layout.addWidget(note)
        layout.addStretch(1)
        layout.addLayout(line)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        show_all(self)

    def save(self) -> None:
        path, _kind = QFileDialog.getSaveFileName(
            self, "Save Dashboard File",
            os.path.join(os.path.expanduser("~/Downloads"), "netgen-telemetry-dashboard.json"),
            "Grafana dashboard (*.json)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(telemetry_dashboard.text())
        except OSError as exc:
            QMessageBox.warning(self, "Save Dashboard File",
                                f"The file could not be saved: {exc.strerror or exc}")
            return
        QMessageBox.information(self, "Save Dashboard File", f"Saved: {path}")
