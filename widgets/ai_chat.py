"""The chat of Netgen AI: a question, and the answer as it comes from the
netgen server, with what was looked at."""
from __future__ import annotations

import html
import time
from typing import Any, Callable, Dict, List

from PyQt5.QtCore import QSize, Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QFontMetrics
from PyQt5.QtWidgets import (
    QComboBox, QGridLayout, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from utils import ai_client
from utils.devices_tab_background import in_background
from widgets.ai_text import AnswerView, rendered
from widgets.ai_worker import NO_SERVER, drop, failure, refusal

WELCOME = ("**Netgen AI** answers from what this server measures, its devices, streams and ports, and from "
           "netgen's guides. It can also write a script for you.\n\nIt changes nothing on the server.")
FOR_ALL = ("What is wrong right now?", "Which streams lost packets?", "How do I send at line rate?",
           "Write a script that sends traffic and checks the loss")
FOR_ONE = ("Is it up? If not, why?", "Explain its BGP state", "What should I check first?")
LINK = ("QPushButton { background: transparent; border: none; color: #2563eb; font-size: 12px; font-weight: 500; "
        "min-height: 22px; padding: 2px 4px; text-align: left; }"
        "QPushButton:hover { color: #153e9f; text-decoration: underline; }"
        "QPushButton:disabled { color: #8a94a5; background: transparent; }")


class ChatRequest(QThread):
    """One question"""
    heard = pyqtSignal(str)             # a piece of the answer
    answered = pyqtSignal(object)       # all of it, see ai_client.chat()
    failed = pyqtSignal(str)

    def __init__(self, server: str, question: str, before: List[Dict[str, str]], device: str):
        super().__init__()
        self.server, self.question, self.before, self.device = server, question, before, device
        self.over = False       # nobody waits for it any more

    def run(self):
        try:
            said = ai_client.chat(self.server, self.question, self.before, self.device,
                                  self.heard.emit, lambda: self.over)
        except ai_client.Failed as exc:
            self.failed.emit(str(exc) if exc.response is None else refusal(exc.response))
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(failure(exc, self.server))
        else:
            if said:
                self.answered.emit(said)


class Question(QPlainTextEdit):
    """Grows with its text. Return sends, Shift+Return starts a new line."""
    sent = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.setPlaceholderText("Ask about your devices, streams or netgen itself, or paste a log…")
        self.setTabChangesFocus(True)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.textChanged.connect(self.updateGeometry)

    def sizeHint(self):  # noqa: N802 - Qt override
        lines = min(8, max(1, self.document().lineCount()))
        return QSize(300, QFontMetrics(self.font()).lineSpacing() * lines + 26)

    minimumSizeHint = sizeHint  # noqa: N815 - Qt override

    def keyPressEvent(self, event):  # noqa: N802 - Qt override
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and not event.modifiers() & Qt.ShiftModifier:
            self.sent.emit()
        else:
            super().keyPressEvent(event)


class DeviceChoice(QComboBox):
    """The devices of the server that is asked. A name that is not among them
    can be typed when `free`."""

    def __init__(self, first: str = "", free: bool = False):
        super().__init__()
        self._first, self._wanted, self._name = first, "", ""
        self.setEditable(free)
        self.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.show_devices([])

    def show_devices(self, devices: List[Dict[str, str]]) -> None:
        chosen = self.device() or self._wanted
        self.clear()
        if self._first:
            self.addItem(self._first, "")
        for device in devices:
            self.addItem(device["name"], device["id"])
        self.choose(chosen, self._name)

    def choose(self, device: str, name: str = "") -> None:
        """By its id or name, also before the list has come. name: shown when
        the server does not know the id"""
        self._wanted, self._name = device, name
        at = max(self.findData(device), self.findText(device)) if device else (0 if self._first else -1)
        if at >= 0:
            self.setCurrentIndex(at)
        elif self.isEditable():
            self.setEditText(name or device)
        elif self._first:
            self.setCurrentIndex(0)

    def device(self) -> str:
        """Its id, or the text that was typed"""
        text = self.currentText().strip()
        at = self.findText(text)
        return str(self.itemData(at) or "") if at >= 0 else text


class ChatTab(QWidget):
    def __init__(self, server: Callable[[], str], server_name: Callable[[], str]):
        super().__init__()
        self._server, self._server_name = server, server_name
        self.turns: List[Dict[str, str]] = []       # what was said, for the next question
        self.worker = None
        self._question, self._text, self._began = "", "", 0.0
        self._codes_before = 0

        about = QLabel("About:")
        self.device = DeviceChoice("The whole server")
        self.device.setToolTip("What you ask is about this device, unless your question names another one.")
        self.device.currentIndexChanged.connect(lambda _i: self._suggest())
        self.new = QPushButton("New Conversation")
        self.new.setStyleSheet(LINK)
        self.new.setAutoDefault(False)
        self.new.clicked.connect(lambda _on=False: self.clear())
        top = QHBoxLayout()
        top.addWidget(about)
        top.addWidget(self.device)
        top.addStretch()
        top.addWidget(self.new)

        self.view = AnswerView()
        self.view.setStyleSheet("QTextBrowser { font-size: 13px; padding: 6px 10px; }")

        self.suggestions = QWidget()
        self._row = QGridLayout(self.suggestions)       # two and two, so that a small window has room
        self._row.setHorizontalSpacing(24)
        self._row.setVerticalSpacing(0)
        self._row.setContentsMargins(4, 0, 4, 0)
        self._row.setColumnStretch(2, 1)

        self.input = Question()
        self.input.sent.connect(self.send)
        self.button = QPushButton("Send")
        self.button.setAutoDefault(False)
        self.button.setFixedWidth(90)
        self.button.clicked.connect(lambda _on=False: self.stop() if self.worker else self.send())
        ask = QHBoxLayout()
        ask.setSpacing(10)
        ask.addWidget(self.input, 1)
        ask.addWidget(self.button, 0, Qt.AlignBottom)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(8)
        layout.addLayout(top)
        layout.addWidget(self.view, 1)
        layout.addWidget(self.suggestions)
        layout.addLayout(ask)

        self._draw = QTimer(self)       # the pieces come faster than it can be drawn
        self._draw.setSingleShot(True)
        self._draw.setInterval(120)
        self._draw.timeout.connect(self._show_so_far)
        self._wait = QTimer(self)
        self._wait.setInterval(1000)
        self._wait.timeout.connect(self._show_waiting)
        self.clear()

    # ----------------------------------------------------------- to ask

    def send(self) -> None:
        question = self.input.toPlainText().strip()
        if question and not self.worker:
            self.input.clear()
            self.ask(question)

    def ask(self, question: str) -> None:
        self.stop()
        if not self.turns and self._question == "":
            self.view.empty()       # the welcome
        self.suggestions.hide()
        self._question, self._text, self._began = question, "", time.monotonic()
        chosen = self.device.currentText() if self.device.device() else ""
        about = f" <span style='color:#5a6472;'>· about {html.escape(chosen)}</span>" if chosen else ""
        self.view.add("<table width='100%' cellpadding='10' cellspacing='0' style='margin-top:10px; margin-bottom:4px;'>"
                      f"<tr><td bgcolor='#e6f0ff'><b>You</b>{about}<br/>"
                      f"<span style='white-space:pre-wrap;'>{html.escape(question)}</span></td></tr></table>")
        self._codes_before = len(self.view.codes)
        self.view.add("")
        server = self._server()
        if not server:
            self._failed(NO_SERVER)
            return
        self.worker = worker = ChatRequest(server, question, list(self.turns), self.device.device())
        worker.heard.connect(self._heard)
        worker.answered.connect(self._answered)
        worker.failed.connect(self._failed)
        self.button.setText("Stop")
        self._show_waiting()
        self._wait.start()
        worker.start()
        self.view.to_the_end()

    def stop(self) -> None:
        """What has come so far stays."""
        if self.worker:
            self.worker.over = True
            drop(self.worker)
            self._finish("", "Stopped.")

    def other_server(self) -> None:
        """What was said before is about another server: it stays to be read,
        but the next question does not build on it."""
        self.stop()
        self.device.choose("")
        if self.turns:
            self.turns.clear()
            self.view.add(f"<p style='color:#5a6472; margin-top:14px;'><i>From here on: "
                          f"{html.escape(self._server_name() or 'no server')}</i></p>")

    def clear(self) -> None:
        self.stop()
        self.turns.clear()
        self._question = ""
        self.view.empty()
        self.view.add(rendered(WELCOME, self.view.codes))
        self._suggest()

    # ----------------------------------------------------------- the answer

    def _heard(self, text: str) -> None:
        self._text += text
        self._wait.stop()
        if not self._draw.isActive():
            self._draw.start()

    def _show_waiting(self) -> None:
        seconds = int(time.monotonic() - self._began)
        text = "Netgen AI reads the devices and streams…" if seconds < 4 else f"Netgen AI thinks… {seconds} s"
        if seconds >= 15:
            text += ". Without a graphics card a server needs up to a minute."
        self.view.change(f"<p style='color:#5a6472;'><i>{text}</i></p>")

    def _put(self, markdown: str, below: str = "", buttons: bool = True) -> None:
        del self.view.codes[self._codes_before:]
        self.view.change(rendered(markdown, self.view.codes, buttons) + below)

    def _show_so_far(self) -> None:
        if self.worker:
            self._put(self._text, buttons=False)

    def _answered(self, said: Dict[str, Any]) -> None:
        seen = said.get("looked_at") if isinstance(said.get("looked_at"), list) else []
        runs = {"gpu": " (GPU)", "cpu": " (CPU)", "both": " (GPU and CPU)"}.get((said.get("runs_on") or {}).get("on"), "")
        who = (f"{said.get('model')} on {self._server_name()}{runs}" if said.get("source") == "local_llm" else
               f"{said.get('model')}, a cloud AI" if said["answered"] else "netgen itself, without an AI")
        below = " · ".join([f"{who}, {time.monotonic() - self._began:.0f} s",
                            *(["looked at " + ", ".join(map(str, seen))] if seen else [])])
        note = str(said.get("note") or "") if said["answered"] else ""
        self._text = said["response"]
        self._finish(note, below)

    def _failed(self, why: str) -> None:
        self._finish(f"❌ {why}")

    def _finish(self, note: str, below: str = "") -> None:
        """note: what the user has to know. below: small, grey."""
        self.worker = None
        self._wait.stop()
        self._draw.stop()
        self.button.setText("Send")
        under = f"<p style='color:#9c5800;'>{html.escape(note)}</p>" if note else ""
        if below:
            under += f"<p style='color:#7a8494; font-size:11px;'>{html.escape(below)}</p>"
        self._put(self._text, under)
        if self._text.strip():
            self.turns += [{"role": "user", "content": self._question},
                           {"role": "assistant", "content": self._text}]

    # ----------------------------------------------------------- around it

    def _suggest(self) -> None:
        """Questions to start with, as long as nothing was asked"""
        while self._row.count():
            widget = self._row.takeAt(0).widget()
            if widget:
                widget.deleteLater()
        for n, text in enumerate(FOR_ONE if self.device.device() else FOR_ALL):
            button = QPushButton(text)
            button.setStyleSheet(LINK)
            button.setAutoDefault(False)
            button.setCursor(Qt.PointingHandCursor)
            button.clicked.connect(lambda _on=False, q=text: self.ask(q))
            self._row.addWidget(button, n // 2, n % 2)
        self.suggestions.setVisible(not self.turns and not self.worker)

    def look_for_devices(self, *others) -> None:
        """The devices of the server that is asked now, also for the other tabs"""
        server = self._server()

        def came(devices, error):
            if server == self._server() and not error:
                for choice in (self.device, *others):
                    choice.show_devices(devices)
        if server:
            in_background(self, lambda: ai_client.devices(server), came)
        else:
            came([], None)
