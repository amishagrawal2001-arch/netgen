"""Netgen AI, tab Code Generator: a task in, a script out. It is shown exactly
as it came, with what netgen's own check found wrong with it."""
from __future__ import annotations

from typing import Any, Callable, Dict

from PyQt5.QtGui import QFontDatabase
from PyQt5.QtWidgets import (
    QApplication, QComboBox, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget,
)

from utils import ai_client
from widgets.ai_text import parts, save_code
from widgets.ai_worker import NO_SERVER, AIRequest, drop

LANGUAGES = ("Python", "Bash", "Go", "YAML", "JSON")
KINDS = (("Script", "script"), ("Function", "function"), ("Class", "class"), ("Configuration", "configuration"),
         ("Template", "template"))
EXAMPLES = ("Send 1000 packets per second from ens1f0 to ens1f1 for 20 seconds and print the loss",
            "Create a router with BGP on ens1f0, wait until BGP is up, then remove it",
            "Print a table of the streams that run, every 5 seconds")
# What older servers send when no AI model wrote the code: an empty frame.
_EMPTY = ("# TODO: Implement functionality", "# TODO: Add YAML configuration based on requirements",
          '"todo": "Add configuration based on requirements"', "code generation not yet implemented")


def fixed_font() -> str:
    """The name of a font for code that is there"""
    have = set(QFontDatabase().families())
    return next((name for name in ("Menlo", "Consolas", "DejaVu Sans Mono", "Liberation Mono", "Ubuntu Mono")
                 if name in have), QFontDatabase.systemFont(QFontDatabase.FixedFont).family())


class CodeTab(QWidget):
    def __init__(self, server: Callable[[], str]):
        super().__init__()
        self._server = server
        self.worker = None

        self.task = QPlainTextEdit()
        self.task.setPlaceholderText("What should the code do? For example:\n" + "\n".join(EXAMPLES))
        self.task.setTabChangesFocus(True)
        self.task.setFixedHeight(96)
        self.language = QComboBox()
        self.language.addItems(LANGUAGES)
        wanted = str(ai_client.settings().get("code_generation_language") or "").lower()
        self.language.setCurrentIndex(next((i for i, name in enumerate(LANGUAGES) if name.lower() == wanted), 0))
        self.kind = QComboBox()
        for name, value in KINDS:
            self.kind.addItem(name, value)
        self.button = QPushButton("Generate")
        self.button.setAutoDefault(False)
        self.button.clicked.connect(lambda _on=False: self.start())
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.note.hide()
        self.code = QPlainTextEdit()
        self.code.setReadOnly(True)
        self.code.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.code.setPlaceholderText("The code. Read it before you run it: the AI can be wrong.")
        # A style sheet of the window has a font of its own.
        self.code.setStyleSheet("QPlainTextEdit { font-family: %r; font-size: 12px; background: #f5f6f8; }"
                                % fixed_font())
        self.copy = QPushButton("Copy")
        self.copy.clicked.connect(lambda _on=False: QApplication.clipboard().setText(self.code.toPlainText()))
        self.save = QPushButton("Save…")
        self.save.clicked.connect(lambda _on=False: save_code(self, self.code.toPlainText(), self._language))
        self._language = "python"
        for button in (self.copy, self.save):
            button.setAutoDefault(False)
            button.setProperty("quiet", True)
            button.setEnabled(False)

        row = QHBoxLayout()
        row.addWidget(QLabel("Language:"))
        row.addWidget(self.language)
        row.addSpacing(12)
        row.addWidget(QLabel("Kind:"))
        row.addWidget(self.kind)
        row.addStretch()
        row.addWidget(self.button)
        below = QHBoxLayout()
        below.addStretch()
        below.addWidget(self.copy)
        below.addWidget(self.save)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(8)
        layout.addWidget(self.task)
        layout.addLayout(row)
        layout.addWidget(self.note)
        layout.addWidget(self.code, 1)
        layout.addLayout(below)

    def stop(self) -> None:
        drop(self.worker)
        self.worker = None
        self.button.setEnabled(True)

    def _tell(self, text: str, color: str = "#5a6472") -> None:
        self.note.setText(text)
        self.note.setStyleSheet(f"color: {color};")
        self.note.setVisible(bool(text))

    def start(self) -> None:
        task = self.task.toPlainText().strip()
        if not self.button.isEnabled():
            return
        if not self._server():
            self._tell(NO_SERVER, "#b42318")
            return
        if not task:
            self._tell("Write what the code should do first.", "#b42318")
            self.task.setFocus()
            return
        self._language = self.language.currentText().lower()
        self.button.setEnabled(False)
        self.code.clear()
        self.copy.setEnabled(False)
        self.save.setEnabled(False)
        self._tell("Netgen AI writes the code. Without a graphics card a server needs up to a minute…")
        self.worker = AIRequest(self._server(), "/api/ai/code/generate", {
            "prompt": task, "language": self._language, "code_type": self.kind.currentData(),
            **ai_client.wishes()}, 300)
        self.worker.answered.connect(self._answered)
        self.worker.failed.connect(self._failed)
        self.worker.start()

    def _answered(self, said: Dict[str, Any]) -> None:
        self.button.setEnabled(True)
        said = said if isinstance(said, dict) else {}
        text = str(said.get("code") or "")
        blocks = [p.text for p in parts(text) if p.code]
        code = blocks[0] if len(blocks) == 1 else text      # an older server sends the fence too
        if not code.strip():
            self._failed("The AI gave no code. Ask again, or describe the task in other words.")
            return
        if "problems" not in said and any(mark in code for mark in _EMPTY):
            self._failed("No AI answered, the server only sent an empty frame. Install one: "
                         "Install → Install Netgen AI…")
            return
        self.code.setPlainText(code.strip("\n") + "\n")
        own = next((n for n, line in enumerate(code.strip("\n").split("\n")) if "the part for this task" in line), 0)
        self.code.verticalScrollBar().setValue(own)     # above it is netgen's own class
        self.copy.setEnabled(True)
        self.save.setEnabled(True)
        wrong = [str(p) for p in said.get("problems") or ()]
        who = f"Written by {said['model']}. " if said.get("model") else ""
        if wrong:
            self._tell("⚠️ netgen checked the code and found: " + " ".join(wrong) + " Correct this first, or press "
                       "Generate again.", "#9c5800")
        else:
            above = "The part above it is netgen's own class, which it uses. " if own else ""
            self._tell(f"{who}{above}Read it before you run it: the AI can be wrong. {said.get('note') or ''}".strip())

    def _failed(self, why: str) -> None:
        self.button.setEnabled(True)
        self._tell(f"❌ {why}", "#b42318")
