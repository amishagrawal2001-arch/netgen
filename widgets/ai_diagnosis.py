"""Netgen AI, tab Troubleshooting: what netgen sees of a device and what
helps, then the words of the AI about it."""
from __future__ import annotations

import html
from typing import Any, Callable, Dict

from PyQt5.QtWidgets import (
    QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget,
)

from utils import ai_client
from utils.local_time import local_time
from widgets.ai_chat import DeviceChoice
from widgets.ai_text import AnswerView, rendered
from widgets.ai_worker import NO_SERVER, AIRequest, drop

GREY = "color:#7a8494; font-size:11px;"


def _steps(steps: Any) -> str:
    listed = [f"<li>{html.escape(str(s))}</li>" for s in steps or () if str(s).strip()]
    return f"<ol>{''.join(listed)}</ol>" if listed else ""


def _sure(share: Any) -> str:
    """How sure it is, in words: 0.95 is no measured number."""
    if not isinstance(share, (int, float)) or share <= 0:
        return ""
    return "certain" if share >= .9 else "likely" if share >= .6 else "possible"


def shown(said: Dict[str, Any], explains: bool = False) -> str:
    """HTML of a diagnosis. explains: the words of the AI are still to come."""
    parts = []
    name = said.get("device_name") or said.get("device_id") or ""
    if name:
        parts.append(f"<h3>{html.escape(str(name))}: {html.escape(str(said.get('diagnosis') or 'diagnosis'))}</h3>")
    if said.get("state"):
        parts.append(f"<p style='{GREY}'>{html.escape(str(said['state']))}</p>")
    sure = _sure(said.get("confidence"))
    parts.append(f"<p><b>{html.escape(str(said.get('root_cause') or 'No cause was found.'))}</b>"
                 + (f" <span style='{GREY}'>({sure})</span>" if sure else "") + "</p>")
    parts.append(_steps(said.get("solutions")))
    more = [m for m in said.get("more") or () if isinstance(m, dict)]
    if more:
        parts.append("<h4>Also seen</h4>")
        parts += [f"<p>{html.escape(str(m.get('what')))}</p>{_steps(m.get('do'))}" for m in more]
    before = [b for b in said.get("solved_before") or () if isinstance(b, dict)]
    if before:
        parts.append("<h4>What helped this device before</h4><ul>" + "".join(
            f"<li>{html.escape(str(b.get('solution')))}"
            f" <span style='{GREY}'>{html.escape(local_time(b.get('when'))[:16])}</span></li>" for b in before) + "</ul>")
    if said.get("explanation"):
        parts.append(f"<h4>Netgen AI</h4>{rendered(str(said['explanation']), [], buttons=False)}")
        if said.get("model"):
            parts.append(f"<p style='{GREY}'>{html.escape(str(said['model']))}</p>")
    elif explains:
        parts.append(f"<p style='{GREY}'><i>Netgen AI writes more about it…</i></p>")
    if said.get("note"):
        parts.append(f"<p style='{GREY}'>{html.escape(str(said['note']))}</p>")
    return "".join(parts)


class Solved(QDialog):
    """What helped, for the next time"""

    def __init__(self, parent, device: str, guess: str = ""):
        super().__init__(parent)
        self.setWindowTitle("What Solved It?")
        self.setMinimumWidth(520)
        text = QLabel(f"Write down what helped {html.escape(device)}. The server shows it when this device has a "
                      "problem again, to everybody who uses this server.")
        text.setWordWrap(True)
        self.what = QPlainTextEdit(guess)
        self.what.setPlaceholderText("For example: the neighbour had the wrong AS number, corrected to 65001.")
        self.what.setTabChangesFocus(True)
        self.what.setFixedHeight(110)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Cancel).setProperty("quiet", True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        save = buttons.button(QDialogButtonBox.Save)
        self.what.textChanged.connect(lambda: save.setEnabled(bool(self.text())))
        save.setEnabled(bool(self.text()))
        layout = QVBoxLayout(self)
        layout.addWidget(text)
        layout.addWidget(self.what)
        layout.addWidget(buttons)

    def text(self) -> str:
        return self.what.toPlainText().strip()


class DiagnosisTab(QWidget):
    def __init__(self, server: Callable[[], str]):
        super().__init__()
        self._server = server
        self.workers = []
        self.said: Dict[str, Any] = {}

        self.device = DeviceChoice(free=True)
        self.device.lineEdit().setPlaceholderText("Choose a device")
        self.device.lineEdit().returnPressed.connect(self.start)
        self.device.setMinimumWidth(260)
        self.button = QPushButton("Diagnose")
        self.button.setAutoDefault(False)
        self.button.clicked.connect(lambda _on=False: self.start())
        self.symptoms = QPlainTextEdit()
        self.symptoms.setPlaceholderText("What do you see? For example: BGP flaps every few minutes. (Not needed: "
                                         "netgen looks at the device itself.)")
        self.symptoms.setTabChangesFocus(True)
        self.symptoms.setFixedHeight(64)
        self.view = AnswerView()
        self.view.setPlaceholderText("What netgen sees of the device comes at once, what the AI says about it "
                                     "some seconds later.")
        self.solved = QPushButton("This Solved It…")
        self.solved.setAutoDefault(False)
        self.solved.setProperty("quiet", True)
        self.solved.setToolTip("Write down what helped, for the next time.")
        self.solved.setEnabled(False)
        self.solved.clicked.connect(lambda _on=False: self._keep())
        self.kept = QLabel()
        self.kept.setWordWrap(True)

        top = QHBoxLayout()
        top.addWidget(QLabel("Device:"))
        top.addWidget(self.device, 1)
        top.addWidget(self.button)
        below = QHBoxLayout()
        below.addWidget(self.kept, 1)
        below.addWidget(self.solved)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(8)
        layout.addLayout(top)
        layout.addWidget(self.symptoms)
        layout.addWidget(self.view, 1)
        layout.addLayout(below)

    def stop(self) -> None:
        for worker in self.workers:
            drop(worker)
        self.workers.clear()
        self.button.setEnabled(True)

    def _ask(self, path, body, answered, failed, seconds) -> None:
        worker = AIRequest(self._server(), path, body, seconds)
        worker.answered.connect(answered)
        worker.failed.connect(failed)
        self.workers.append(worker)
        worker.start()

    def start(self) -> None:
        device = self.device.device()
        if not self.button.isEnabled():
            return
        self.stop()
        self.kept.clear()
        self.solved.setEnabled(False)
        if not self._server():
            self.view.setPlainText(NO_SERVER)
            return
        if not device:
            self.view.setPlainText("Choose a device first.")
            self.device.setFocus()
            return
        self.button.setEnabled(False)
        self.view.setPlainText("Looking at the device…")
        body = {"device_id": device, "symptoms": {"description": self.symptoms.toPlainText().strip()}}

        def first(said):
            # An older server writes no "state", and has said everything.
            explains = "state" in (said or {})
            self._show(said or {}, explains)
            if explains:
                self._ask("/api/ai/troubleshoot", {**body, **ai_client.wishes()},
                          lambda more: self._show(more or said), lambda why: self._show({**said, "note": why}), 200)
        self._ask("/api/ai/troubleshoot", {**body, "explain": False}, first, self._failed, 60)

    def _show(self, said: Dict[str, Any], explains: bool = False) -> None:
        self.said = said
        self.view.setHtml(shown(said, explains))
        self.button.setEnabled(not explains)
        self.solved.setEnabled(bool(said.get("device_id")))

    def _failed(self, why: str) -> None:
        self.view.setPlainText(f"❌ {why}")
        self.button.setEnabled(True)

    def _keep(self) -> None:
        name = str(self.said.get("device_name") or self.said.get("device_id"))
        dialog = Solved(self.window(), name, (self.said.get("solutions") or [""])[0])
        saved, text = dialog.exec_() == QDialog.Accepted, dialog.text()
        dialog.deleteLater()
        if not saved:
            return
        self.solved.setEnabled(False)

        def failed(why):
            self.solved.setEnabled(True)
            self.kept.setText(f"❌ {why}")
        self._ask("/api/ai/train-case", {
            "device_id": self.said["device_id"], "solution": text,
            "root_cause": str(self.said.get("root_cause") or ""),
            "symptoms": {"description": self.symptoms.toPlainText().strip()}},
            lambda said: self.kept.setText("✅ " + str((said or {}).get("message") or "Saved.")), failed, 30)
