"""A window for something that the collector talks to: it asks that one before
anything is saved. Add Switch and Add Telemetry Server are made of it."""
from __future__ import annotations

import html
from typing import Any, Dict, Optional

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QVBoxLayout, QWidget)

from utils import telemetry_client as tc
from utils.devices_tab_background import in_background
from widgets.dpdk_cards import colored
from widgets.scroll_body import in_scroll_area, show_all


class AskFirstDialog(QDialog):
    PATH = ""           # of the server: PATH/test, PATH, PATH/<id>
    WHAT = ""           # "Switch"
    ASKS = ""           # what is said while it is asked
    FAILS = ""          # the title of the question when it does not work
    NO_TEST: tuple = ("name",)      # a change of these needs no new test

    def __init__(self, window, server: str, about: Optional[Dict[str, Any]] = None):
        super().__init__(window)
        about = about or {}
        self.server, self.known_id = server, str(about.get("id") or "")
        self.saved: Optional[Dict[str, Any]] = None
        self._before = about if self.known_id else {}
        self._tested: Any = None        # the settings that the last good test had
        self._busy = False
        self.setWindowTitle(f"{'Edit' if self.known_id else 'Add'} {self.WHAT}")
        self.setMinimumWidth(620)

    def settings(self) -> Dict[str, Any]:
        raise NotImplementedError

    def _missing(self) -> str:
        """What the user still has to give, or \"\""""
        raise NotImplementedError

    def _finish(self, body: QWidget) -> None:
        """The answer and the buttons below the fields"""
        self.said = QLabel()
        self.said.setWordWrap(True)
        self.said.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.said.setMinimumHeight(self.said.fontMetrics().height() * 2 + 6)
        self.said.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.test_button = self._button("Test Connection", self.test)
        self.save_button = self._button("Save" if self.known_id else f"Add {self.WHAT}", self.save)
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

    @staticmethod
    def _button(name, what) -> QPushButton:
        button = QPushButton(name)
        button.setAutoDefault(False)
        button.clicked.connect(lambda _checked=False: what())
        return button

    def showEvent(self, event) -> None:
        super().showEvent(event)
        show_all(self)

    def _changed(self, *_args) -> None:
        if not self._busy:
            self.said.clear()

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
            then(answer or tc.Answer(None, str(error), 0))
        in_background(self, lambda: tc.ask(self.server, path, body, method, seconds), answered)

    def test(self, then=None) -> None:
        """Ask it. Then `then(whether it works, text, whether the netgen server
        itself refused)`."""
        if self._busy:
            return
        missing = self._missing()
        if missing:
            self._say("bad", missing)
            return
        asked = self.settings()
        self._say("note", self.ASKS)

        def answered(answer):
            said = answer.data if isinstance(answer.data, dict) else {}
            good = not answer.error and bool(said.get("ok"))
            text = tc.sentence(answer.error) if answer.error else said.get("text") or ""
            if good:
                self._tested = asked
            self._say("bad" if not good else "warn" if said.get("missing") or said.get("warn")
                      else "ok", ("✓ " if good else "✗ ") + text)
            if then:
                then(good, text, bool(answer.error))
        self._ask(self.PATH + "/test", {**asked, "id": self.known_id}, "POST", answered, 180)

    # ---------------------------------------------------------------- to save

    def _needs_test(self) -> bool:
        now = {k: v for k, v in self.settings().items() if k not in self.NO_TEST}
        tested = {k: v for k, v in (self._tested or {}).items() if k not in self.NO_TEST}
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
                self, self.FAILS, f"{text}\n\nSave it all the same? Once "
                "it is started, netgen tries again all the time.", QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No) == QMessageBox.Yes:
            self._save()

    def _save(self) -> None:
        def answered(answer):
            if answer.error:
                self._say("bad", tc.sentence(answer.error))
                return
            self.saved = answer.data
            self.accept()
        path = self.PATH + (f"/{self.known_id}" if self.known_id else "")
        self._say("note", "Saves…")
        self._ask(path, self.settings(), "PUT" if self.known_id else "POST", answered, 30)
