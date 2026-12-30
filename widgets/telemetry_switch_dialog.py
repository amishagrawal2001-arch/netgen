"""Add a switch to the collector, or change it. The server asks the switch
before anything is saved."""
from __future__ import annotations

import html
from typing import Any, Dict, Optional

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPushButton, QSpinBox, QVBoxLayout, QWidget)

from utils import telemetry_client
from utils.devices_tab_background import in_background
from utils.telemetry_client import ask, sentence
from utils.telemetry_gnmi import DEFAULT_EVERY, DEFAULT_KINDS, DEFAULT_PORT
from utils.wide_form import WideForm
from widgets.dpdk_cards import colored
from widgets.scroll_body import in_scroll_area, show_all

ENCRYPTION = (("none", "None"), ("tls", "TLS"), ("tls-unchecked", "TLS, any certificate"))
NOTES = {"none": "The password crosses the network unencrypted.",
         "tls": "The server has to know the certificate of the switch.",
         "tls-unchecked": "Encrypted, but nobody checks that it is the right switch."}
OWN_PATH = "/interfaces/interface/state/counters"


class SwitchDialog(QDialog):
    """`about`: the switch to change, or what was found: name, address, port."""

    def __init__(self, window, server: str, runs_on: str, about: Optional[Dict[str, Any]] = None):
        super().__init__(window)
        about = about or {}
        self.server, self.switch_id = server, str(about.get("id") or "")
        self.saved: Optional[Dict[str, Any]] = None
        self._before = about if self.switch_id else {}
        self._tested: Any = None        # the settings that the last good test had
        self._busy = False
        self.setWindowTitle("Edit Switch" if self.switch_id else "Add Switch")
        self.setMinimumWidth(620)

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
        self.every.setToolTip("How often the switch sends new values. More often loads it more, "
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
        chosen = about.get("data") if self.switch_id else DEFAULT_KINDS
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

        self.said = QLabel()
        self.said.setWordWrap(True)
        self.said.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.said.setMinimumHeight(self.said.fontMetrics().height() * 2 + 6)
        self.said.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.test_button = self._button("Test Connection", self.test)
        self.save_button = self._button("Save" if self.switch_id else "Add Switch", self.save)
        self.save_button.setDefault(True)
        self.cancel_button = self._button("Cancel", self.reject)
        line = QHBoxLayout()
        line.addWidget(self.test_button)
        line.addStretch(1)
        line.addWidget(self.save_button)
        line.addWidget(self.cancel_button)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.addWidget(in_scroll_area(body), 1)
        layout.addWidget(self.said)
        layout.addLayout(line)
        self.encryption.currentIndexChanged.connect(self._note)
        self._note()
        for field in (self.name, self.address, self.user, self.password, self.own):
            field.textEdited.connect(self._changed)
        for field in (self.port, self.every):
            field.valueChanged.connect(self._changed)
        self.encryption.currentIndexChanged.connect(self._changed)
        for box in self.kinds.values():
            box.toggled.connect(self._changed)
        (self.user if self.address.text() and not self.switch_id else self.name).setFocus()

    @staticmethod
    def _line(*parts) -> QWidget:
        """Widgets beside each other; a number is empty room."""
        line = QWidget()
        layout = QHBoxLayout(line)
        layout.setContentsMargins(0, 0, 0, 0)
        for part in parts:
            if isinstance(part, int):
                layout.addStretch(part)
            else:
                layout.addWidget(part, 1 if isinstance(part, (QLineEdit, QLabel))
                                 and part is parts[-1] else 0)
        return line

    def showEvent(self, event) -> None:
        super().showEvent(event)
        show_all(self)

    @staticmethod
    def _button(name, what) -> QPushButton:
        button = QPushButton(name)
        button.setAutoDefault(False)
        button.clicked.connect(lambda _checked=False: what())
        return button

    def _note(self, *_args) -> None:
        key = self.encryption.currentData()
        self.encryption_note.setText(colored("note" if key == "tls" else "warn", NOTES[key], self))

    def _changed(self, *_args) -> None:
        if not self._busy:
            self.said.clear()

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

    # ---------------------------------------------------------------- the test

    def _say(self, kind: str, text: str) -> None:
        self.said.setText(colored(kind, html.escape(text), self))

    def _ask(self, path: str, body: Any, method: str, then, seconds: float) -> None:
        self._busy = True
        self.test_button.setEnabled(False)
        self.save_button.setEnabled(False)

        def answered(answer, error):
            self._busy = False
            self.test_button.setEnabled(True)
            self.save_button.setEnabled(True)
            then(answer or telemetry_client.Answer(None, str(error), 0))
        in_background(self, lambda: ask(self.server, path, body, method, seconds), answered)

    def test(self, then=None) -> None:
        """Ask the switch. `then(True or False, text)` instead of a text when
        the test belongs to something else."""
        if self._busy:
            return
        missing = self._missing()
        if missing:
            self._say("bad", missing)
            return
        asked = self.settings()
        self._say("note", "Asks the switch, this takes some seconds…")

        def answered(answer):
            said = answer.data if isinstance(answer.data, dict) else {}
            good = not answer.error and bool(said.get("ok"))
            text = sentence(answer.error) if answer.error else said.get("text") or ""
            if good:
                self._tested = asked
            self._say("ok" if good and not said.get("missing") else "warn" if good else "bad",
                      ("✓ " if good else "✗ ") + text)
            if then:
                then(good, text, bool(answer.error))
        self._ask("/api/telemetry/switches/test", {**asked, "id": self.switch_id}, "POST",
                  answered, 180)

    # ---------------------------------------------------------------- to save

    def _needs_test(self) -> bool:
        """Not when only the name changes, or how often: the login and the
        paths are the same."""
        now = {k: v for k, v in self.settings().items() if k not in ("name", "every")}
        tested = {k: v for k, v in (self._tested or {}).items() if k not in ("name", "every")}
        before = {k: self._before.get(k) for k in now}
        return now != tested and now != before

    def save(self) -> None:
        if self._busy:
            return
        missing = self._missing()
        if missing:
            self._say("bad", missing)
        elif self._needs_test():
            self.test(self._after_test)
        else:
            self._save()

    def _after_test(self, good: bool, text: str, refused: bool) -> None:
        if good:
            self._save()
        elif not refused and QMessageBox.question(
                self, "The Switch Sends Nothing", f"{text}\n\nSave it all the same? netgen "
                "tries again all the time.", QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No) == QMessageBox.Yes:
            self._save()

    def _save(self) -> None:
        def answered(answer):
            if answer.error:
                self._say("bad", sentence(answer.error))
                return
            self.saved = answer.data
            self.accept()
        path = "/api/telemetry/switches" + (f"/{self.switch_id}" if self.switch_id else "")
        self._say("note", "Saves…")
        self._ask(path, self.settings(), "PUT" if self.switch_id else "POST", answered, 30)
