"""How the user's own client reads from netgen: Grafana, Prometheus, Telegraf
or a script. The steps, the login and ready-made settings."""
import os

from PyQt5.QtCore import QSize, Qt
from PyQt5.QtGui import QFontDatabase
from PyQt5.QtWidgets import (
    QApplication, QComboBox, QDialog, QFileDialog, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget)

from utils import telemetry_connect as connect, telemetry_dashboard
from widgets.scroll_body import show_all

STEPS = {
    "grafana": (
        "In Grafana, open <b>Connections → Data sources → Add data source</b> and choose "
        "<b>Prometheus</b>.",
        "Copy the address below into <b>Prometheus server URL</b>.",
        "Under <b>Authentication</b> choose <b>Basic authentication</b>, and copy the user name "
        "and the password.",
        "Press <b>Save &amp; test</b>. Grafana says that it can query the Prometheus API.",
        "Save the dashboard file below. In Grafana open <b>Dashboards → New → Import</b>, choose "
        "the file, and then the data source at the top of the dashboard."),
    "prometheus": (
        "Put this into <b>prometheus.yml</b> of your Prometheus. If it has <b>scrape_configs</b> "
        "already, add only what is below that line.",
        "Let it read its settings again: <b>kill -HUP</b>, or start it again.",
        "Its page <b>Status → Target health</b> shows netgen as UP."),
    "telegraf": (
        "Save this on the computer of your Telegraf as "
        "<b>/etc/telegraf/telegraf.d/netgen.conf</b>.",
        "Let it read its settings again: <b>systemctl reload telegraf</b>.",
        "Your Telegraf then sends the numbers where it sends its others, InfluxDB for example."),
    "other": (
        "Everything that can query Prometheus works: give it the address and the login.",
        "A script asks <b>/api/v1/query</b>, or <b>/api/v1/query_range</b> for a time span. "
        "An example is below."),
}
CLIENTS = (("grafana", "Grafana"), ("prometheus", "Prometheus"), ("telegraf", "Telegraf"),
           ("other", "Another client or a script"))
FILES = {"grafana": ("netgen-telemetry-dashboard.json", "Grafana dashboard (*.json)"),
         "prometheus": ("netgen-prometheus.yml", "Prometheus settings (*.yml)"),
         "telegraf": ("netgen.conf", "Telegraf settings (*.conf)")}


class SettingsText(QPlainTextEdit):
    """As high as its text, or lower on a small screen"""

    def __init__(self):
        super().__init__()
        self.setReadOnly(True)
        self.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.setMinimumHeight(6 * self.fontMetrics().lineSpacing())

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt override
        rows = min(18, self.blockCount() + 2)
        return QSize(super().sizeHint().width(), rows * self.fontMetrics().lineSpacing() + 12)


class ConnectDialog(QDialog):
    """With `login` the client reads the database at `address`. Without one it
    reads the netgen servers `sources` directly: that needs no telemetry."""

    def __init__(self, window, address: str = "", login=None, sources=(), stopped=False):
        super().__init__(window)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle("Connect a Client")
        self.setMinimumWidth(640)
        self.source, self.login, self.sources = address, login, list(sources)
        self.stopped = stopped
        self.client = QComboBox()
        for key, name in CLIENTS:
            if login or key in ("prometheus", "telegraf"):
                self.client.addItem(name, key)
        top = QHBoxLayout()
        top.addWidget(QLabel("Your client:"))
        top.addWidget(self.client)
        top.addStretch(1)
        self.steps = QLabel()
        self.steps.setWordWrap(True)

        self.login_part = QWidget()
        grid = QGridLayout(self.login_part)
        grid.setContentsMargins(0, 0, 0, 0)
        self.fields = {}
        for row, (name, value) in enumerate((
                ("Address", address), ("User name", (login or {}).get("user", "")),
                ("Password", (login or {}).get("password", "")))):
            field = self.fields[name] = QLineEdit(value)
            field.setReadOnly(True)
            copy = QPushButton("Copy")
            copy.setAutoDefault(False)
            copy.clicked.connect(lambda _c=False, f=field: QApplication.clipboard().setText(f.text()))
            grid.addWidget(QLabel(f"{name}:"), row, 0, Qt.AlignRight)
            grid.addWidget(field, row, 1)
            grid.addWidget(copy, row, 2)

        self.text = SettingsText()
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.note.setStyleSheet("color: #64748b;")
        self.copy_button = QPushButton("Copy Settings")
        self.copy_button.setAutoDefault(False)
        self.copy_button.clicked.connect(
            lambda _c=False: QApplication.clipboard().setText(self.text.toPlainText()))
        self.save_button = QPushButton()
        self.save_button.setDefault(True)
        self.save_button.clicked.connect(self.save)
        close = QPushButton("Close")
        close.setAutoDefault(False)
        close.clicked.connect(self.reject)
        line = QHBoxLayout()
        line.addWidget(self.save_button)
        line.addWidget(self.copy_button)
        line.addStretch(1)
        line.addWidget(close)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.addLayout(top)
        layout.addWidget(self.steps)
        layout.addWidget(self.login_part)
        layout.addWidget(self.text, 1)
        layout.addWidget(self.note)
        layout.addLayout(line)
        self.client.currentIndexChanged.connect(self._follow)
        self._follow()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        show_all(self)

    def _follow(self, *_args) -> None:
        client = self.client.currentData()
        self.steps.setText("<ol style='margin-left:-18px;'>" + "".join(
            f"<li style='margin-bottom:6px;'>{s}</li>" for s in STEPS[client]) + "</ol>")
        self.login_part.setVisible(client in ("grafana", "other"))
        text = self._settings(client)
        self.text.setVisible(bool(text))
        self.text.setPlainText(text)
        self.text.updateGeometry()
        self.copy_button.setVisible(bool(text))
        self.copy_button.setText("Copy Example" if client == "other" else "Copy Settings")
        self.save_button.setVisible(client in FILES)
        self.save_button.setText("Save Dashboard File…" if client == "grafana" else
                                 "Save Settings File…")
        self.note.setText(self._note(client))
        if self.isVisible():
            show_all(self)

    def _settings(self, client: str) -> str:
        if client == "grafana":
            return ""
        if self.login is None:
            return (connect.prometheus_servers if client == "prometheus" else
                    connect.telegraf_servers)(self.sources)
        make = {"prometheus": connect.prometheus_database, "telegraf": connect.telegraf_database,
                "other": connect.script}[client]
        return make(self.source, self.login["user"], self.login["password"])

    def _note(self, client: str) -> str:
        if self.login is None:
            return ("Your client reads streams, loss, ports and devices of each netgen server. The "
                    "computer that it runs on has to reach these addresses. For the counters of "
                    "your switches and for the test report, install telemetry on one server.")
        secret = " The password is in these settings." if client != "grafana" else ""
        stopped = " The telemetry server is stopped: it answers after Start." if self.stopped else ""
        return f"The computer that runs your client has to reach {self.source}.{secret}{stopped}"

    def save(self) -> None:
        client = self.client.currentData()
        name, kind = FILES[client]
        title = self.save_button.text().rstrip("…")
        path, _kind = QFileDialog.getSaveFileName(
            self, title, os.path.join(os.path.expanduser("~/Downloads"), name), kind)
        if not path:
            return
        text = telemetry_dashboard.text() if client == "grafana" else self.text.toPlainText()
        try:
            # With a password in it, it is for this user only.
            mode = 0o644 if client == "grafana" else 0o600
            with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "w",
                      encoding="utf-8") as f:
                f.write(text)
        except OSError as exc:
            QMessageBox.warning(self, title,
                                f"The file could not be saved: {exc.strerror or exc}")
            return
        QMessageBox.information(self, title, f"Saved: {path}")
