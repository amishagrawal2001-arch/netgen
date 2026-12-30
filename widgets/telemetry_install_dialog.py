"""Install telemetry on a netgen server: what it needs is checked first. A
server without internet gets the programs through this computer."""
from __future__ import annotations

import html
import threading
from typing import Any, Dict, List

from PyQt5.QtCore import QTimer, Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QComboBox, QDialog, QHBoxLayout, QLabel, QProgressBar, QPushButton, QVBoxLayout)

from utils import telemetry_client as tc
from utils.devices_tab_background import in_background
from utils.dpdk_orchestrator import install_reason
from utils.install_log import Reader
from utils.server_errors import login_problem
from utils.server_release import DownloadStopped
from widgets.dpdk_cards import checks_html, colored
from widgets.install_log_view import InstallLogView
from widgets.scroll_body import in_scroll_area

ABOUT = ("Two programs come onto this server: <b>Telegraf</b> collects from your switches, "
         "<b>Prometheus</b> stores the values and answers queries on port 9090, with a user and "
         "a password. One netgen server is enough, it reads the others as well. The data stays "
         "for 7 days, at most 10 GB; both can be changed in the server console.")


class TelemetryInstallDialog(QDialog):
    doing = pyqtSignal(str, int)        # from the thread: (what, percent)

    def __init__(self, window, servers: List[str], titles: Dict[str, str], first: str):
        super().__init__(window)
        self.setWindowTitle("Install Telemetry")
        self._titles, self._servers = titles, servers
        self._stop = threading.Event()
        self._reader, self._shown = Reader(), 0
        self._step = "check"        # what the button does: "check", "bring", "install", "close"
        self._turn = 0              # an answer for the server chosen before is not for this one
        self._missed = 0
        self._asks_log = False
        self._following = ""
        self.installed = False

        self.server_box = QComboBox()
        for server in servers:
            self.server_box.addItem(titles.get(server, server), server)
        self.server_box.setCurrentIndex(max(0, self.server_box.findData(first)))
        self.server_box.currentIndexChanged.connect(self._other_server)
        about = QLabel(ABOUT)
        about.setWordWrap(True)
        self.checks = QLabel()
        self.checks.setWordWrap(True)
        self.checks.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.checks.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.checks.setContentsMargins(4, 4, 4, 4)
        self.checks_area = in_scroll_area(self.checks)
        self.log = InstallLogView()
        self.log.hide()
        self.progress = QProgressBar()
        self.progress.hide()
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.go = QPushButton("Install")
        self.go.setDefault(True)
        self.go.clicked.connect(lambda _c=False: self._go())
        self.close_button = QPushButton("Close")
        self.close_button.setAutoDefault(False)
        self.close_button.clicked.connect(self.reject)
        self.doing.connect(self._show_doing)

        top, bottom = QHBoxLayout(), QHBoxLayout()
        top.addWidget(QLabel("Install it on:"))
        top.addWidget(self.server_box, 1)
        bottom.addStretch(1)
        bottom.addWidget(self.go)
        bottom.addWidget(self.close_button)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.addLayout(top)
        layout.addWidget(about)
        layout.addWidget(self.checks_area, 1)
        layout.addWidget(self.log, 1)
        layout.addWidget(self.progress)
        layout.addWidget(self.status)
        layout.addLayout(bottom)
        self.resize(720, 520)
        self._timer = QTimer(self)
        self._timer.setInterval(1500)
        self._timer.timeout.connect(self._ask_log)
        self._other_server()

    @property
    def server(self) -> str:
        return self.server_box.currentData()

    def _say(self, text: str, kind: str = "note") -> None:
        self.status.setText(colored(kind, html.escape(text), self))

    def _in_turn(self, work, then) -> None:
        """then(answer, error), but not when another server was chosen meanwhile"""
        turn = self._turn
        in_background(self, work, lambda answer, error:
                      then(answer, error) if turn == self._turn else None)

    def _show_step(self, step: str, name: str) -> None:
        self._step = step
        self.go.setText(name)
        self.go.setEnabled(True)
        self.go.setFocus()

    # ----------------------------------------------------------------- to check

    def _other_server(self, *_args) -> None:
        self._turn += 1
        self._asks_log = False
        self._check()

    def _check(self) -> None:
        self.go.setEnabled(False)
        self.log.hide()
        self.checks_area.show()
        self.checks.clear()
        self._say("Checks the server: internet, disk space, port…")
        server = self.server

        def work():
            running = tc.ask(server, "/api/admin/install_tool/telemetry/log")
            if (running.data or {}).get("running"):
                return running, None
            return running, tc.ask(server, "/api/admin/install_checks/telemetry?fresh=1", seconds=120)
        self._in_turn(work, self._checked)

    def _checked(self, answers, error) -> None:
        running, checks = answers or (None, None)
        if running is not None and (running.data or {}).get("running"):
            self._follow("An install runs on this server already. This is its log.")
            return
        why = str(error) if error else checks.error
        if why:
            self._say(login_problem(checks.code, why) if checks and checks.code in (401, 403)
                      else tc.sentence(why), "bad")
            self._show_step("check", "Check Again")
            return
        found = checks.data
        stops = [r for r in found.get("checks") or () if r.get("state") == "stop"]
        if stops and all(r.get("can_bring") for r in stops):
            # Its text is for the console, which can't do it.
            found = {**found, "can_start": True, "summary": "The install can start from here.",
                     "checks": [{**r, "state": "note", "fix": ""} if r in stops else r
                                for r in found["checks"]]}
        self.checks.setText(checks_html(found, self))
        if not stops:
            self._say("Ready to install. It takes about a minute, the download included.")
            self._show_step("install", "Install")
        elif all(r.get("can_bring") for r in stops):
            self._say("This server has no internet. This computer can download both programs "
                      "(210 MB) and copy them there.")
            self._show_step("bring", "Download and Install")
        else:
            self._say("Fix this on the server first.", "bad")
            self._show_step("check", "Check Again")

    # --------------------------------------------------------------- to install

    def _go(self) -> None:
        if self._step == "close":
            self.accept()
        elif self._step == "check":
            self._check()
        elif self._step == "bring":
            self._bring()
        else:
            self._install()

    def _working(self, on: bool) -> None:
        self.server_box.setEnabled(not on)
        self.go.setEnabled(not on)
        self.progress.setVisible(on)

    def _show_doing(self, what: str, percent: int) -> None:
        if what:
            self._say(what + "…")
        if percent >= 0:
            self.progress.setRange(0, 100)
            self.progress.setValue(percent)

    def _bring(self) -> None:
        from utils.telemetry_bring import bring
        self._working(True)
        self._show_doing("Downloads both programs", 0)
        server = self.server
        self._in_turn(lambda: bring(server, lambda what: self.doing.emit(what, -1),
                                    lambda percent: self.doing.emit("", percent),
                                    self._stop.is_set), self._brought)

    def _brought(self, _answer, error) -> None:
        if error is None:
            self._install()
            return
        self._working(False)
        if not isinstance(error, DownloadStopped):
            self._say(str(error), "bad")
        self._show_step("bring", "Try Again")

    def _install(self) -> None:
        self._working(True)
        self.progress.setRange(0, 0)
        self._say("Starts the install…")
        server = self.server
        self._in_turn(lambda: tc.ask(server, "/api/admin/install_tool/telemetry", {}, seconds=30),
                      self._started)

    def _started(self, answer, error) -> None:
        why = str(error) if error else answer.error
        if why:
            self._working(False)
            self._say(login_problem(answer.code, why) if answer and answer.code in (401, 403)
                      else tc.sentence(why), "bad")
            self._show_step("install", "Try Again")
            return
        self._follow("Installs telemetry…")

    # --------------------------------------------------------------- to follow it

    def _follow(self, what: str) -> None:
        self._working(True)
        self.progress.setRange(0, 0)
        self._say(what)
        self._reader.reset()
        self._shown = self._missed = 0
        self.log.clear()
        self.checks_area.hide()
        self.log.show()
        self._following = what
        self._timer.start()
        self._ask_log()

    def _ask_log(self) -> None:
        if self._asks_log:
            return
        self._asks_log = True
        server = self.server
        self._in_turn(lambda: tc.ask(server, "/api/admin/install_tool/telemetry/log"), self._read_log)

    def _read_log(self, answer, error) -> None:
        self._asks_log = False
        if not self._timer.isActive():
            return
        if error or answer.error:
            self._missed += 1
            if self._missed > 3:
                self._say(f"No log from the server: {error or answer.error}. The install may go on "
                          "there. Asks again…", "warn")
            return
        if self._missed:
            self._missed = 0
            self._say(self._following)
        self._add_log(answer.data)
        if not answer.data.get("running"):
            self._timer.stop()
            self._ended(answer.data)

    def _add_log(self, said: Dict[str, Any]) -> None:
        text = said.get("log") or ""
        if len(text) < self._shown:         # another log
            self._shown = 0
        new, self._shown = text[self._shown:], len(text)
        if not said.get("running") and not new.endswith("\n"):
            new += "\n"
        self.log.add_lines([line for line in self._reader.feed(new) if line[0].strip()])

    def _ended(self, said: Dict[str, Any]) -> None:
        reason = install_reason(said.get("log"), "TELEMETRY")
        if said.get("return_code") != 0:
            self._working(False)
            self._say(tc.sentence(reason or "The install failed: the log above says why"), "bad")
            self._show_step("check", "Check Again")
            return
        self.installed = True
        others = [s for s in self._servers if s != self.server]
        if not others:
            self._done(reason, "")
            return
        self._say("Lets it read the other netgen servers…")
        server = self.server

        def work():
            """Each by itself: one that does not answer must not stop the others."""
            why = [tc.read_servers(server, [other]) for other in others]
            return [w for w in why if w]
        self._in_turn(work, lambda why, error: self._done(
            reason, str(error) if error else " ".join(why or ())))

    def _done(self, reason: str, others: str) -> None:
        self._working(False)
        text = "Telemetry is installed. Now add your switches in the Telemetry tab."
        for more in (tc.sentence(reason) if reason else "",
                     f"Not every other netgen server can be read: {others}" if others else ""):
            text += f" {more}" if more else ""
        self._say(text, "warn" if reason or others else "ok")
        self.close_button.hide()
        self._show_step("close", "Done")

    def done(self, result: int) -> None:
        """An install that runs goes on on the server. A download ends."""
        self._stop.set()
        self._timer.stop()
        super().done(result)
