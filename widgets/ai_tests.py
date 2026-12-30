"""Netgen AI, tab Run Tests: a pytest script runs on the netgen server, for
its devices, for switches, or for nothing but the server itself."""
from __future__ import annotations

import csv
import html
import re
from typing import Any, Callable, Dict, List, Tuple

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QCheckBox, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QPushButton,
    QSpinBox, QSplitter, QVBoxLayout, QWidget,
)

from widgets.ai_code import fixed_font
from widgets.ai_text import AnswerView, save_code
from widgets.ai_worker import NO_SERVER, AIRequest, drop

MARKS = {"passed": ("✅", "#1a7f37"), "failed": ("❌", "#b42318"), "error": ("❌", "#b42318"),
         "skipped": ("➖", "#7a8494")}
_PORT = re.compile(r"""^(SEND|RECEIVE) = os\.environ\.get\("\1"\) or (['"])(.*?)\2""", re.M)


def names_of(text: str) -> List[str]:
    return list(dict.fromkeys(n.strip() for n in re.split(r"[,;\n]", text) if n.strip()))


def from_csv(path: str) -> List[Tuple[str, Dict[str, str]]]:
    """[(name or address, login)]. Raises OSError, and ValueError with what is
    wrong with the file."""
    with open(path, encoding="utf-8-sig", newline="") as file:
        rows = [{str(k or "").strip().lower(): str(v or "").strip() for k, v in row.items() if not isinstance(v, list)}
                for row in csv.DictReader(file)]

    def one_of(row, *columns):
        return next((row[c] for c in columns if row.get(c)), "")
    found = []
    for row in rows:
        name = one_of(row, "device_name", "device_id", "name", "device", "host", "address", "ip")
        login = {"username": one_of(row, "user", "username", "user_name"),
                 "password": one_of(row, "password", "pass"), "port": one_of(row, "port")}
        if name:
            found.append((name, {k: v for k, v in login.items() if v}))
    if not found:
        raise ValueError("The file has no devices. Its first line has to name the columns: name,user,password")
    return found


def shown(said: Dict[str, Any], output: bool = False) -> str:
    """HTML of a result"""
    count = said.get("summary") if isinstance(said.get("summary"), dict) else {}
    parts = []
    if said.get("error"):
        parts.append(f"<p style='color:#b42318;'><b>{html.escape(str(said['error']))}</b></p>")
    tests = [t for t in said.get("tests") or () if isinstance(t, dict)]
    if tests:
        bad = int(count.get("failed") or 0) + int(count.get("error") or 0)
        words = [f"{n} {what}" for n, what in ((count.get("passed"), "passed"), (bad, "failed"),
                                               (count.get("skipped"), "skipped")) if n]
        parts.append(f"<h3>{'❌' if bad else '✅' if count.get('passed') else '➖'} {', '.join(words)}</h3>")
        for test in tests:
            mark, color = MARKS.get(str(test.get("outcome")), MARKS["error"])
            seconds = float(test.get("seconds") or 0)
            parts.append(f"<p style='margin:6px 0 0 0;'>{mark} <b>{html.escape(str(test.get('name')))}</b>"
                         + (f" <span style='color:#7a8494;'>{seconds:.1f} s</span>" if seconds >= .05 else "") + "</p>")
            if test.get("message"):
                parts.append(f"<p style='margin:0 0 0 24px; color:{color}; white-space:pre-wrap;'>"
                             f"{html.escape(str(test['message']))}</p>")
    else:       # an older server has one answer for each device
        for device, row in (said.get("results") or {}).items():
            if isinstance(row, dict) and not said.get("error"):
                good = row.get("status") == "success"
                parts.append(f"<p>{'✅' if good else '❌'} <b>{html.escape(str(device))}</b>: "
                             f"{row.get('passed', 0)} passed, {row.get('failed', 0)} failed</p>")
                if not good and row.get("error"):
                    parts.append(f"<p style='color:#b42318;'>{html.escape(str(row['error']))}</p>")
    text = str(said.get("output") or "\n\n".join(
        str(r.get("output") or "") for r in (said.get("results") or {}).values() if isinstance(r, dict))).strip()
    if text and (output or not tests):
        parts.append(f"<h4>What pytest printed</h4><pre style='white-space:pre-wrap;'>{html.escape(text)}</pre>")
    return "".join(parts)


class TestsTab(QWidget):
    __test__ = False        # not one of pytest's

    def __init__(self, server: Callable[[], str]):
        super().__init__()
        self._server = server
        self.worker = None
        self.said: Dict[str, Any] = {}
        self.logins: Dict[str, Dict[str, str]] = {}
        self._name = "test_netgen"

        self.script = QPlainTextEdit()
        self.script.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.script.setPlaceholderText("The pytest script. Write one in the tab Test Plans, open a file, or paste it "
                                       "here.\n\nThe server runs it, so its devices and ports are at hand. A test that "
                                       "needs a switch takes the fixture `switch`, see the API guide.")
        self.script.setStyleSheet("QPlainTextEdit { font-family: %r; font-size: 12px; }" % fixed_font())
        self.script.textChanged.connect(self._look_for_ports)
        self.open = QPushButton("Open…")
        self.open.clicked.connect(lambda _on=False: self.load())
        self.save = QPushButton("Save…")
        self.save.clicked.connect(lambda _on=False: save_code(self, self.script.toPlainText(), "python", self._name))
        self.devices = QLineEdit()
        self.devices.setPlaceholderText("Only when the script needs some: names, or addresses of switches, with commas")
        self.add = QPushButton("Add")
        self.menu = QMenu(self.add)
        self.add.setMenu(self.menu)
        self.add.setProperty("menu", True)
        self.show_devices([])
        self.ports = {name: QLineEdit() for name in ("SEND", "RECEIVE")}
        self.minutes = QSpinBox()
        self.minutes.setRange(1, 30)
        self.minutes.setValue(5)
        self.minutes.setSuffix(" min")
        self.minutes.setToolTip("The server ends the script after this time.")
        self.run = QPushButton("Run")
        self.run.clicked.connect(lambda _on=False: self.start())
        for button in (self.open, self.save, self.add):
            button.setProperty("quiet", True)
        for button in (self.open, self.save, self.add, self.run):
            button.setAutoDefault(False)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.note.hide()
        self.output = QCheckBox("Show what pytest printed")
        self.output.toggled.connect(lambda _on: self._show())
        self.output.hide()
        self.view = AnswerView()
        self.view.setPlaceholderText("The result of each test.")

        above = QWidget()
        rows = QVBoxLayout(above)
        rows.setContentsMargins(0, 0, 0, 4)
        rows.addWidget(self.script, 1)
        row = QHBoxLayout()
        row.addWidget(QLabel("Devices:"))
        row.addWidget(self.devices, 1)
        row.addWidget(self.add)
        rows.addLayout(row)
        self.port_row = QWidget()
        row = QHBoxLayout(self.port_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(QLabel("Send from:"))
        row.addWidget(self.ports["SEND"], 1)
        row.addWidget(QLabel("Receive on:"))
        row.addWidget(self.ports["RECEIVE"], 1)
        rows.addWidget(self.port_row)
        row = QHBoxLayout()
        row.addWidget(self.open)
        row.addWidget(self.save)
        row.addStretch()
        row.addWidget(QLabel("At most:"))
        row.addWidget(self.minutes)
        row.addWidget(self.run)
        rows.addLayout(row)
        below = QWidget()
        rows = QVBoxLayout(below)
        rows.setContentsMargins(0, 4, 0, 0)
        rows.addWidget(self.note)
        rows.addWidget(self.view, 1)
        rows.addWidget(self.output)
        self.parts = QSplitter(Qt.Vertical)
        self.parts.addWidget(above)
        self.parts.addWidget(below)
        self.parts.setStretchFactor(0, 1)
        self.parts.setStretchFactor(1, 1)
        self.parts.setChildrenCollapsible(False)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.addWidget(self.parts)
        self._look_for_ports()

    def stop(self) -> None:
        drop(self.worker)
        self.worker = None
        self.run.setEnabled(True)

    def _tell(self, text: str, bad: bool = False) -> None:
        self.note.setText(text)
        self.note.setStyleSheet(f"color: {'#b42318' if bad else '#5a6472'};")
        self.note.setVisible(bool(text))

    # ------------------------------------------------------------- the script

    def set_script(self, text: str, name: str = "") -> None:
        self._name = "test_" + (re.sub(r"\W+", "_", name.lower()).strip("_")[:40] or "netgen")
        self.script.setPlainText(text)
        self.view.empty()
        self.output.hide()
        self._tell("")

    def _look_for_ports(self) -> None:
        """A script with traffic takes its ports from here."""
        found = {name: value for name, _q, value in _PORT.findall(self.script.toPlainText())}
        for name, field in self.ports.items():
            field.setPlaceholderText(found.get(name) or "port")
        self.port_row.setVisible(bool(found))
        self.save.setEnabled(bool(self.script.toPlainText().strip()))

    def load(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Open a Script", "", "Python (*.py);;All files (*)")
        if not path:
            return
        try:
            with open(path, encoding="utf-8") as file:
                text = file.read()
        except (OSError, ValueError) as exc:
            why = getattr(exc, "strerror", "") or "it is not a text file"
            QMessageBox.warning(self, "Open a Script", f"The file can't be opened: {why}.")
            return
        self.set_script(text)
        self._name = re.sub(r".*[/\\]|\.py$", "", path)

    # ------------------------------------------------------------ the devices

    def show_devices(self, devices: List[Dict[str, str]]) -> None:
        self.menu.clear()
        for device in devices:
            self.menu.addAction(device["name"], lambda n=device["name"]: self.add_devices([n]))
        if devices:
            self.menu.addSeparator()
        self.menu.addAction("From a CSV File…", self.load_devices)

    def add_devices(self, names: List[str]) -> None:
        self.devices.setText(", ".join(dict.fromkeys(names_of(self.devices.text()) + names)))

    def load_devices(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Open a List of Devices", "", "CSV (*.csv);;All files (*)")
        if not path:
            return
        try:
            found = from_csv(path)
        except (OSError, ValueError, csv.Error) as exc:
            why = getattr(exc, "strerror", "") or (
                "it is not a text file" if isinstance(exc, UnicodeDecodeError) else str(exc))
            QMessageBox.warning(self, "Open a List of Devices", f"The list can't be read: {why}.".replace("..", "."))
            return
        self.logins.update({name: login for name, login in found if login})
        self.add_devices([name for name, _login in found])
        have = sum(bool(login) for _name, login in found)
        self._tell(f"{len(found)} devices, {have} of them with a login. The server gets the logins when you press Run, "
                   "and does not keep them." if have else "")

    # ---------------------------------------------------------------- the run

    def start(self) -> None:
        script, devices = self.script.toPlainText(), names_of(self.devices.text())
        if not self.run.isEnabled():
            return
        if not self._server():
            self._tell(NO_SERVER, True)
            return
        if not script.strip():
            self._tell("There is no script yet. Write one in the tab Test Plans, open a file, or paste it here.", True)
            return
        seconds = self.minutes.value() * 60
        config: Dict[str, Any] = {"timeout": seconds}
        logins = {name: self.logins[name] for name in devices if name in self.logins}
        if logins:
            config["device_credentials"] = logins
        ports = {name: field.text().strip() for name, field in self.ports.items() if field.text().strip()}
        if ports and not self.port_row.isHidden():
            config["env"] = ports
        self.run.setEnabled(False)
        self.said = {}
        self.view.empty()
        self.output.hide()
        self._tell(f"The server runs the script, for {seconds // 60} min at most…")
        self.worker = AIRequest(self._server(), "/api/ai/pytest/execute-devices", {
            "pytest_script": script, "device_ids": devices, "test_config": config}, seconds + 60)
        self.worker.answered.connect(self._came)
        self.worker.failed.connect(self._failed)
        self.worker.start()

    def _came(self, said: Any) -> None:
        self.run.setEnabled(True)
        self.said = said if isinstance(said, dict) else {}
        self._tell("")
        self.output.setVisible(bool(self.said.get("tests") and self.said.get("output")))
        self._show()

    def _failed(self, why: str) -> None:
        self.run.setEnabled(True)
        self._tell(f"❌ {why}", True)

    def _show(self) -> None:
        self.view.empty()
        self.view.add(shown(self.said, self.output.isChecked()) or "<p>The server sent no result.</p>")
        self.view.verticalScrollBar().setValue(0)
