"""Add a telemetry server of the user that is somewhere else, or change it:
the collector sends it everything that it stores."""
from __future__ import annotations

from typing import Any, Dict, Optional

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QCheckBox, QComboBox, QLabel, QLineEdit, QVBoxLayout, QWidget

from utils.telemetry_forward import write_url
from utils.telemetry_gnmi import Wrong
from utils.wide_form import WideForm
from widgets.dpdk_cards import colored
from widgets.scroll_body import show_all
from widgets.telemetry_ask_first import AskFirstDialog

LOGINS = (("none", "None"), ("password", "User name and password"), ("token", "Token"))
NEEDS = ("The server has to take data from others (remote write). Prometheus does when it is "
         "started with --web.enable-remote-write-receiver. Grafana Mimir, Grafana Cloud, "
         "VictoriaMetrics and Thanos do too: give the whole address with its path.")


class TelemetryServerDialog(AskFirstDialog):
    PATH = "/api/telemetry/destinations"
    WHAT = "Telemetry Server"
    ASKS = "Sends one test value…"
    FAILS = "The Server Takes No Data"

    def __init__(self, window, server: str, runs_on: str, about: Optional[Dict[str, Any]] = None):
        super().__init__(window, server, about)
        about = self._before
        self.name = QLineEdit(about.get("name") or "")
        self.name.setPlaceholderText("As you want to see it in the table")
        self.address = QLineEdit(about.get("address") or "")
        self.address.setPlaceholderText("metrics.example:9090, or the whole address with its path")
        self.sends_to = QLabel()
        self.sends_to.setTextFormat(Qt.PlainText)
        self.login = QComboBox()
        for key, name in LOGINS:
            self.login.addItem(name, key)
        self.login.setCurrentIndex(max(0, self.login.findData(about.get("login") or "none")))
        self.login_note = QLabel()
        self.user = QLineEdit(about.get("user") or "")
        self.secret = QLineEdit()
        self.secret.setEchoMode(QLineEdit.Password)
        if about.get("has_secret"):
            self.secret.setPlaceholderText("Not changed")
        self.any_certificate = QCheckBox("Accept any certificate")
        self.any_certificate.setToolTip("Encrypted, but nobody checks that it is the right server.")
        self.any_certificate.setChecked(bool(about.get("any_certificate")))

        body = QWidget()
        page = QVBoxLayout(body)
        page.setContentsMargins(0, 0, 0, 0)
        self.form = form = WideForm()
        form.setLabelAlignment(Qt.AlignRight)
        form.addRow("Name:", self.name)
        form.addRow("Address:", self.address)
        form.addRow("Sends to:", self.sends_to)
        form.addRow("", self.any_certificate)
        form.addRow("Login:", self._line(self.login, self.login_note))
        form.addRow("User name:", self.user)
        self.secret_label = QLabel()
        form.addRow(self.secret_label, self.secret)
        self.runs_on = QLabel(f"{runs_on}, everything that it stores")
        self.runs_on.setTextFormat(Qt.PlainText)
        form.addRow("Sent by:", self.runs_on)
        page.addLayout(form)
        needs = QLabel(NEEDS)
        needs.setWordWrap(True)
        needs.setStyleSheet("color: #64748b;")
        page.addWidget(needs)
        page.addStretch(1)
        self._finish(body)

        for field in (self.name, self.address, self.user, self.secret):
            field.textEdited.connect(self._changed)
        self.address.textChanged.connect(self._follow)
        self.login.currentIndexChanged.connect(self._follow)
        self.login.currentIndexChanged.connect(self._changed)
        self.any_certificate.toggled.connect(self._changed)
        self._follow()
        self.name.setFocus()

    def _where(self) -> str:
        try:
            return write_url(self.address.text())
        except Wrong:
            return ""

    def _follow(self, *_args) -> None:
        """The fields that the choice needs, and what it means"""
        where, login = self._where(), self.login.currentData()
        self.sends_to.setText(where or "…")
        self.any_certificate.setVisible(where.startswith("https:"))
        self.form.labelForField(self.user).setVisible(login == "password")
        self.user.setVisible(login == "password")
        self.secret_label.setText("Token:" if login == "token" else "Password:")
        self.secret_label.setVisible(login != "none")
        self.secret.setVisible(login != "none")
        what = "token" if login == "token" else "password"
        self.login_note.setText(colored("warn", f"The {what} crosses the network unencrypted.", self)
                                if login != "none" and where.startswith("http:") else "")
        if self.isVisible():
            show_all(self)

    def settings(self) -> Dict[str, Any]:
        login = self.login.currentData()
        where = self._where()
        said = {"name": self.name.text().strip(), "address": where or self.address.text().strip(),
                "login": login, "user": self.user.text().strip() if login == "password" else "",
                "any_certificate": where.startswith("https:") and self.any_certificate.isChecked()}
        kept = self._before.get("has_secret") and login == self._before.get("login")
        if login != "none" and (self.secret.text() or not kept):
            said["secret"] = self.secret.text()
        return said

    def _missing(self) -> str:
        said = self.settings()
        for field, empty, text in (
                (self.address, not said["address"], "Give the address of the telemetry server."),
                (self.name, not said["name"], "Give the telemetry server a name."),
                (self.user, said["login"] == "password" and not said["user"], "Give the user name."),
                (self.secret, said.get("secret") == "", "Give the token." if said["login"] == "token"
                 else "Give the password.")):
            if empty:
                field.setFocus()
                return text
        try:
            write_url(said["address"])
        except Wrong as exc:
            self.address.setFocus()
            return str(exc)
        return ""
