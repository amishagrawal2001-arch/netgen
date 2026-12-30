"""Add a switch to the collector, or change it. The server asks the switch
before anything is saved."""
from __future__ import annotations

from typing import Any, Dict, Optional

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QCheckBox, QComboBox, QFrame, QGridLayout, QLabel, QLineEdit, QSpinBox, QVBoxLayout, QWidget)

from utils import telemetry_client
from utils.telemetry_gnmi import DEFAULT_EVERY, DEFAULT_KINDS, DEFAULT_PORT
from utils.wide_form import WideForm
from widgets.dpdk_cards import colored
from widgets.telemetry_ask_first import AskFirstDialog

ENCRYPTION = (("none", "None"), ("tls", "TLS"), ("tls-unchecked", "TLS, any certificate"))
NOTES = {"none": "The password crosses the network unencrypted.",
         "tls": "The server has to know the certificate of the switch.",
         "tls-unchecked": "Encrypted, but nobody checks that it is the right switch."}
OWN_PATH = "/interfaces/interface/state/counters"


class SwitchDialog(AskFirstDialog):
    PATH = "/api/telemetry/switches"
    WHAT = "Switch"
    ASKS = "Asks the switch. This can take up to a minute…"
    TELLS = True
    FAILS = "The Switch Sends Nothing"
    NO_TEST = ("name", "every")     # the login and the paths are the same

    def __init__(self, window, server: str, runs_on: str, about: Optional[Dict[str, Any]] = None):
        super().__init__(window, server, about)
        about = about or {}
        self.name = QLineEdit(about.get("name") or "")
        self.name.setPlaceholderText("As you want to see it in the table and in the database")
        self.address = QLineEdit(about.get("address") or "")
        self.address.setPlaceholderText("Management address of the switch")
        self.port = QSpinBox()
        self.port.setRange(1, 65535)
        self.port.setValue(int(about.get("port") or DEFAULT_PORT))
        self.port.setToolTip("The port of gRPC, as the switch is configured. Some usual ones: "
                             "32767, 57400, 50051, 6030, 8080, 9339.")
        self.user = QLineEdit(about.get("user") or "")
        self.user.setPlaceholderText("A login that may only read is enough")
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.Password)
        if self._before.get("has_password"):
            self.password.setPlaceholderText("Not changed")
        self.encryption = QComboBox()
        for key, name in ENCRYPTION:
            self.encryption.addItem(name, key)
        self.encryption.setCurrentIndex(max(0, self.encryption.findData(
            about.get("encryption") or "none")))
        self.encryption_note = QLabel()
        self.every = QSpinBox()
        self.every.setRange(1, 3600)
        self.every.setSuffix(" s")
        self.every.setValue(int(about.get("every") or DEFAULT_EVERY))
        self.every.setToolTip("How often the switch sends its counts. Links and neighbours come "
                              "every 15 s, optics, CPU and memory every 30 s, or as often as you "
                              "say here when that is longer. More often loads it more, "
                              "and takes more room in the database.")

        body = QWidget()
        page = QVBoxLayout(body)
        page.setContentsMargins(0, 0, 0, 0)
        form = WideForm()
        form.setLabelAlignment(Qt.AlignRight)
        form.addRow("Name:", self.name)
        form.addRow("Address:", self.address)
        form.addRow("How:", self._line(QLabel("gNMI"), 1, QLabel("Port:"), self.port))
        form.addRow("User name:", self.user)
        form.addRow("Password:", self.password)
        form.addRow("Encryption:", self._line(self.encryption, self.encryption_note))
        form.addRow("New values every:", self._line(self.every, 1))
        self.runs_on = QLabel(f"{runs_on}, over the management network")
        self.runs_on.setTextFormat(Qt.PlainText)
        form.addRow("Runs on:", self.runs_on)
        page.addLayout(form)

        frame = QFrame()
        frame.setObjectName("data")
        frame.setStyleSheet("#data { border: 1px solid #cbd5e1; border-radius: 6px; }")
        grid = QGridLayout(frame)
        self.kinds: Dict[str, QCheckBox] = {}
        chosen = about.get("data") if self.known_id else DEFAULT_KINDS
        for number, (key, name) in enumerate(telemetry_client.KIND_NAMES):
            box = self.kinds[key] = QCheckBox(name)
            box.setChecked(key in (chosen or ()))
            grid.addWidget(box, number // 2, number % 2)
        self.own = QLineEdit(" ".join(about.get("own_paths") or ()))
        self.own.setPlaceholderText(f"Optional, e.g. {OWN_PATH}")
        self.own.setToolTip("A gNMI path of your own, or several with a space between them.")
        grid.addWidget(self._line(QLabel("Own path:"), self.own), 3, 0, 1, 2)
        page.addWidget(frame)
        page.addStretch(1)

        self._finish(body)
        self.encryption.currentIndexChanged.connect(self._note)
        self._note()
        for field in (self.name, self.address, self.user, self.password, self.own):
            field.textEdited.connect(self._changed)
        for field in (self.port, self.every):
            field.valueChanged.connect(self._changed)
        self.encryption.currentIndexChanged.connect(self._changed)
        for box in self.kinds.values():
            box.toggled.connect(self._changed)
        (self.user if self.address.text() and not self.known_id else self.name).setFocus()

    def _note(self, *_args) -> None:
        key = self.encryption.currentData()
        self.encryption_note.setText(colored("note" if key == "tls" else "warn", NOTES[key], self))

    # ------------------------------------------------------------ the settings

    def settings(self) -> Dict[str, Any]:
        said = {
            "name": self.name.text().strip(), "address": self.address.text().strip(),
            "port": self.port.value(), "user": self.user.text().strip(),
            "encryption": self.encryption.currentData(), "every": self.every.value(),
            "data": [key for key, box in self.kinds.items() if box.isChecked()],
            "own_paths": self.own.text().replace(",", " ").split()}
        if self.password.text() or not self._before.get("has_password"):
            said["password"] = self.password.text()
        return said

    def _missing(self) -> str:
        said = self.settings()
        if not said["address"]:
            self.address.setFocus()
            return "Give the address of the switch."
        if not said["name"]:
            self.name.setFocus()
            return "Give the switch a name."
        if not said["data"] and not said["own_paths"]:
            return "Choose at least one kind of data, or give a path of your own."
        return ""

    def begin_like(self, before: Dict[str, Any]) -> None:
        """The next of several switches: with the login of the one before."""
        self.port.setValue(before["port"])
        self.user.setText(before["user"])
        self.password.setText(before["password"])
        self.encryption.setCurrentIndex(self.encryption.findData(before["encryption"]))
        self.every.setValue(before["every"])
        for key, box in self.kinds.items():
            box.setChecked(key in before["data"])
        self.own.setText(" ".join(before["own_paths"]))
        self._say("note", "The login is that of the switch before. Change it if this one has "
                          "another.")
