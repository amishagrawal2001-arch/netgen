"""Correct what LLDP says of a device in the Telemetry tab: its name and its
address. Only the list is changed, not the device."""
from __future__ import annotations

from typing import Any, Dict

from PyQt5.QtWidgets import (
    QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit, QVBoxLayout)


class FoundDialog(QDialog):
    def __init__(self, window, about: Dict[str, Any], beside: str):
        super().__init__(window)
        self.setWindowTitle("Edit Found Device")
        self.as_found = about["as_found"]
        self.name, self.address = QLineEdit(about["name"]), QLineEdit(about["address"])
        self.name.setMaxLength(64)
        self.name.setPlaceholderText(self.as_found["name"])
        self.address.setPlaceholderText(self.as_found["address"] or "IP address or name")
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
        form.addRow("Name:", self.name)
        form.addRow("Address:", self.address)
        if beside:
            form.addRow("Connected to:", QLabel(beside))
        note = QLabel("Add Switch… takes this name and address. Nothing is changed on the device.")
        note.setWordWrap(True)
        note.setStyleSheet("color: #64748b;")
        self.buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        self.back = self.buttons.addButton("As It Was Found", QDialogButtonBox.ResetRole)
        self.back.clicked.connect(self._as_found)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        self.address.textChanged.connect(self._check)
        self.name.textChanged.connect(self._check)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(note)
        layout.addWidget(self.buttons)
        self.setMinimumWidth(440)
        self._check()

    def _as_found(self) -> None:
        self.name.setText(self.as_found["name"])
        self.address.setText(self.as_found["address"])

    def _now(self) -> Dict[str, str]:
        return {"name": self.name.text().strip(), "address": self.address.text().strip()}

    def _check(self) -> None:
        self.back.setEnabled(self._now() != self.as_found)
        self.buttons.button(QDialogButtonBox.Save).setEnabled(
            not any(c.isspace() for c in self._now()["address"]))

    def changes(self) -> Dict[str, str]:
        """What differs from what was found. An empty field means: as found."""
        return {k: "" if v == self.as_found[k] else v for k, v in self._now().items()}
