"""Netgen AI, tab Test Plans: what has to work, line by line, becomes test
cases, and a pytest script that netgen can run."""
from __future__ import annotations

import html
import json
from typing import Any, Callable, Dict, List

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QFileDialog, QHBoxLayout, QLabel, QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QPushButton, QSplitter,
    QVBoxLayout, QWidget,
)

from utils import ai_client
from utils.ai import test_plans
from widgets.ai_text import AnswerView, rendered
from widgets.ai_worker import NO_SERVER, AIRequest, drop

EXAMPLE = ("What has to work, one line for each test. With the numbers that count, and the names of your devices, "
           "streams and ports. For example:\n\n"
           "BGP of leaf-1 comes up within 60 seconds\n"
           "The gateway of leaf-1 answers\n"
           "5000 packets per second with VLAN 20 from ens1f0 to ens1f1 arrive without loss")


def document(plan: Dict[str, Any]) -> str:
    return test_plans.document(plan)


def as_page(plan: Dict[str, Any]) -> str:
    return (f"<!doctype html><html><head><meta charset='utf-8'><title>{html.escape(str(plan.get('title') or ''))}"
            "</title><style>body{font:15px/1.5 sans-serif;max-width:50em;margin:2em auto;padding:0 1em}</style>"
            f"</head><body>{rendered(document(plan), [], buttons=False)}</body></html>\n")


class PlanTab(QWidget):
    made_script = pyqtSignal(str, str)      # a script and what it is called, for the tab Run Tests

    def __init__(self, server: Callable[[], str]):
        super().__init__()
        self._server = server
        self.worker = None
        self.plan: Dict[str, Any] = {}
        self.spec: Dict[str, Any] = {}

        self.title = QLineEdit()
        self.title.setPlaceholderText("Name of the plan, for example: BGP to the lab leaf")
        self.wanted = QPlainTextEdit()
        self.wanted.setPlaceholderText(EXAMPLE)
        self.wanted.setTabChangesFocus(True)
        self.make = QPushButton("Make Test Plan")
        self.make.setAutoDefault(False)
        self.make.clicked.connect(lambda _on=False: self.start())
        self.open = QPushButton("Open…")
        self.open.setToolTip("A plan that was saved here")
        self.open.clicked.connect(lambda _on=False: self.load())
        self.save = QPushButton("Save As")
        menu = QMenu(self.save)
        for name, kind in (("Plan (can be opened again)…", "json"), ("Markdown…", "md"), ("Web Page…", "html")):
            menu.addAction(name, lambda k=kind: self.keep(k))
        self.save.setMenu(menu)
        self.save.setProperty("menu", True)
        self.script = QPushButton("Write Pytest")
        self.script.setToolTip("A script that tests this plan. You can read, change and run it in the tab Run Tests.")
        self.script.clicked.connect(lambda _on=False: self.write_script())
        for button in (self.open, self.save, self.script):
            button.setAutoDefault(False)
            button.setProperty("quiet", True)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.note.hide()
        self.view = AnswerView()
        self.view.setPlaceholderText("The plan. For each line it says how netgen can test it, or that a person has "
                                     "to look.")

        ask = QWidget()
        above = QVBoxLayout(ask)
        above.setContentsMargins(0, 0, 0, 4)
        above.addWidget(self.title)
        above.addWidget(self.wanted, 1)
        row = QHBoxLayout()
        row.addWidget(self.open)
        row.addStretch()
        row.addWidget(self.make)
        above.addLayout(row)
        answer = QWidget()
        below = QVBoxLayout(answer)
        below.setContentsMargins(0, 4, 0, 0)
        below.addWidget(self.note)
        below.addWidget(self.view, 1)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(self.save)
        row.addWidget(self.script)
        below.addLayout(row)
        self.parts = QSplitter(Qt.Vertical)
        self.parts.addWidget(ask)
        self.parts.addWidget(answer)
        self.parts.setStretchFactor(0, 2)
        self.parts.setStretchFactor(1, 3)
        self.parts.setChildrenCollapsible(False)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.addWidget(self.parts)
        self._has_plan()

    def stop(self) -> None:
        drop(self.worker)
        self.worker = None
        self._busy(False)

    def _busy(self, busy: bool) -> None:
        self.make.setEnabled(not busy)
        self.open.setEnabled(not busy)
        self._has_plan(not busy)

    def _has_plan(self, free: bool = True) -> None:
        for button in (self.save, self.script):
            button.setEnabled(bool(self.plan) and free)

    def _tell(self, text: str, bad: bool = False) -> None:
        self.note.setText(text)
        self.note.setStyleSheet(f"color: {'#b42318' if bad else '#5a6472'};")
        self.note.setVisible(bool(text))

    def _ask(self, path: str, body: Dict[str, Any], answered, seconds: int) -> None:
        self._busy(True)
        self.worker = AIRequest(self._server(), path, body, seconds)
        self.worker.answered.connect(lambda said: (self._busy(False), answered(said if isinstance(said, dict) else {})))
        self.worker.failed.connect(lambda why: (self._busy(False), self._tell(f"❌ {why}", True)))
        self.worker.start()

    # --------------------------------------------------------------- the plan

    def lines(self) -> List[str]:
        return test_plans.requirements(self.wanted.toPlainText())

    def start(self) -> None:
        if not self.make.isEnabled():
            return
        if not self._server():
            self._tell(NO_SERVER, True)
            return
        if not self.lines():
            self._tell("Write what has to work first, one line for each test.", True)
            self.wanted.setFocus()
            return
        self.spec = {"title": self.title.text().strip() or "Test plan", "requirements": self.lines()}
        self._tell("Netgen AI writes the plan. Without a graphics card a server needs up to a minute…")
        self._ask("/api/ai/test/plan/generate", {"functional_spec": self.spec, **ai_client.wishes()}, self._came, 300)

    def _came(self, said: Dict[str, Any]) -> None:
        plan = test_plans.plan_of(said.get("test_plan"))
        if plan is None:
            self._tell("❌ The server sent no plan. Ask again, or describe the tests in other words.", True)
            return
        self.show_plan(plan)
        who = {"none": "", "": "", "None": ""}.get(str(said.get("model")), f"Written by {said.get('model')}.")
        self._tell(" ".join(filter(None, [who, str(said.get("note") or ""), "Read it before you use it."])))

    def show_plan(self, plan: Dict[str, Any]) -> None:
        self.plan = plan
        self.view.empty()
        self.view.add(rendered(document(plan), self.view.codes))
        self.view.verticalScrollBar().setValue(0)
        self._has_plan()

    def write_script(self) -> None:
        if not self._server():
            self._tell(NO_SERVER, True)
            return
        name = str(self.plan.get("title") or "Test plan")
        self._ask("/api/ai/test/plan/generate-pytest", {"test_plan": self.plan},
                  lambda said: self.made_script.emit(str(said.get("pytest_script") or ""), name), 60)

    # -------------------------------------------------------------- the files

    def keep(self, kind: str) -> None:
        about = {"json": "Plan (*.json)", "md": "Markdown (*.md)", "html": "Web page (*.html)"}[kind]
        path, _ = QFileDialog.getSaveFileName(self, "Save the Test Plan", f"test_plan.{kind}", about)
        if not path:
            return
        text = {"json": lambda: json.dumps({"functional_spec": self.spec, "test_plan": self.plan}, indent=2,
                                           ensure_ascii=False) + "\n",
                "md": lambda: document(self.plan), "html": lambda: as_page(self.plan)}[kind]()
        try:
            with open(path, "w", encoding="utf-8") as file:
                file.write(text)
        except OSError as exc:
            QMessageBox.warning(self, "Save the Test Plan", f"The plan was not saved: {exc.strerror or exc}.")
        else:
            self._tell(f"Saved: {path}")

    def load(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Open a Test Plan", "", "Plan (*.json)")
        if not path:
            return
        try:
            with open(path, encoding="utf-8") as file:
                kept = json.load(file)
        except (OSError, ValueError) as exc:
            why = getattr(exc, "strerror", "") or "it is not a plan that was saved here"
            QMessageBox.warning(self, "Open a Test Plan", f"The file can't be opened: {why}.")
            return
        plan = test_plans.plan_of(kept.get("test_plan", kept) if isinstance(kept, dict) else None)
        if plan is None:
            QMessageBox.warning(self, "Open a Test Plan", "There is no test plan in this file.")
            return
        spec = kept.get("functional_spec")
        self.spec = spec if isinstance(spec, dict) else {}
        self.title.setText(str(self.spec.get("title") or plan.get("title") or ""))
        self.wanted.setPlainText("\n".join(test_plans.requirements(self.spec)))
        self.show_plan(plan)
        self._tell("")
