"""Install a program on a netgen server from the client: what it needs is
checked first, then the log of the install is shown. The server does it, so
the client can be used meanwhile. When the window is closed the status bar
shows how far it is, and a message says how it ended (InstallWatch)."""
from __future__ import annotations

import html
import re
import threading
from typing import Any, Callable, Dict, List, NamedTuple, Optional

from PyQt5.QtCore import QObject, QTimer, Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QApplication, QComboBox, QDialog, QHBoxLayout, QLabel, QMessageBox, QProgressBar, QPushButton, QVBoxLayout)

from utils import telemetry_client as tc
from utils.devices_tab_background import in_background
from utils.dpdk_orchestrator import install_reason
from utils.install_log import Reader
from utils.server_errors import login_problem
from widgets.ai_style import light_fields
from widgets.dpdk_cards import checks_html, colored
from widgets.install_log_view import InstallLogView
from widgets.scroll_body import in_scroll_area

CANT_CANCEL = ("This server runs an older netgen, which can't cancel an install. Upgrade it first: "
               "Install → Install / Upgrade Server…, tab Upgrade running server.")
OLDER = ("This server runs an older netgen, which can't install this from here. Upgrade it first: "
         "Install → Install / Upgrade Server…, tab Upgrade running server.")


class End(NamedTuple):
    good: bool
    text: str
    tone: str       # "ok", "warn", "bad", "note"
    cancelled: bool = False


def log_path(kind: str) -> str:
    return f"/api/admin/install_tool/{kind}/log"


def cancel(server: str, kind: str) -> str:
    """In the background. "" when the server cancels it, or it has just ended;
    else why not"""
    answer = tc.ask(server, f"/api/admin/install/{kind}/cancel", {}, seconds=30)
    if not answer.error or answer.code == 409:
        return ""
    if answer.code in (404, 405):
        return CANT_CANCEL
    return login_problem(answer.code, answer.error) if answer.code in (401, 403) else tc.sentence(answer.error)


class CancelButton(QPushButton):
    """Cancels the install that a window follows, after a question. The
    window passes every answer with the log on to look()."""
    says = pyqtSignal(str, str)     # a line for the user, "note" or "warn"

    def __init__(self, what: str, where: Callable[[], tuple], cancelled: Callable[[], None] = lambda: None):
        """where() -> (server, kind, name of the server). cancelled(): the server has agreed."""
        super().__init__("Cancel Install")
        self._what, self._where, self._cancelled = what, where, cancelled
        self._on = self._going = False      # an install runs; it is being cancelled
        self._turn = 0
        self.setAutoDefault(False)
        self.setProperty("quiet", True)
        self.clicked.connect(lambda _c=False: self._ask())
        self.hide()

    def begin(self) -> None:
        """The window follows an install now."""
        self._turn += 1
        self._on, self._going = True, False
        self._draw(False)

    def over(self) -> None:
        self._turn += 1
        self._on = self._going = False
        self.hide()

    def look(self, said: Dict[str, Any]) -> str:
        """What to tell the user while it is being cancelled, else "" """
        if not said.get("running"):
            return ""
        self._going = self._going or bool(said.get("cancelling"))
        self._draw(bool(said.get("can_cancel")))
        self.setToolTip("" if "can_cancel" in said else CANT_CANCEL)
        return f"Cancels the install… {said.get('cancel_text') or ''}".strip() if self._going else ""

    def _draw(self, can: bool) -> None:
        self.setText("Cancelling…" if self._going else "Cancel Install")
        self.setEnabled(can and not self._going)
        self.show()

    def _agreed(self, name: str) -> bool:
        box = QMessageBox(QMessageBox.Question, "Cancel Install", f"Cancel the install of {self._what} on {name}?",
                          QMessageBox.NoButton, self.window())
        box.setInformativeText("What is there by then stays on the server, and the next install goes on with it.")
        yes = box.addButton("Cancel Install", QMessageBox.DestructiveRole)
        go_on = box.addButton("Let It Go On", QMessageBox.RejectRole)
        box.setDefaultButton(go_on)
        box.setEscapeButton(go_on)
        box.exec_()
        return box.clickedButton() is yes

    def _ask(self) -> None:
        turn = self._turn
        server, kind, name = self._where()
        if not self._agreed(name) or turn != self._turn or not self._on:
            return      # it ended while the question was open
        server, kind, name = self._where()      # after Ollama its language model
        self._going = True
        self._draw(False)
        self.says.emit("Cancels the install…", "note")
        in_background(self, lambda: cancel(server, kind),
                      lambda why, error: self._answered(why or (str(error) if error else ""), turn))

    def _answered(self, why: str, turn: int) -> None:
        if turn != self._turn or not self._on:
            return
        if why:
            self._going = False
            self._draw(why != CANT_CANCEL)
            self.says.emit(f"{why} The install goes on.", "warn")
            return
        self._cancelled()


def percent_of(log: str) -> Optional[int]:
    """How far the download is that runs now, None when none does"""
    lines = (log or "").rstrip().splitlines()
    found = re.search(r"\b(\d{1,3})% of \d+ MB$", lines[-1]) if lines else None
    return min(100, int(found[1])) if found else None


class ToolInstallDialog(QDialog):
    """What is different for each program is in its own class."""
    KIND = ""           # as the server calls it: /api/admin/install_tool/KIND
    THEN = ""           # what the server does by itself after it, also in KIND's words
    THEN_WHAT = ""      # that in the words of the user
    WHAT = ""           # "Netgen AI", for the status bar and the message at the end
    TITLE = ABOUT = ""
    READY = ""          # all is there, the install can start
    STARTS = ""         # while it runs
    DONE = "Done"       # the button at the end
    NO_INTERNET = ""    # the server has none, and this computer can bring the files

    doing = pyqtSignal(str, int)        # from the thread: (what, percent)

    def __init__(self, window, servers: List[str], titles: Dict[str, str], first: str, above=None):
        """window: the client. above: a window that waits for this one; without
        it this is a window like any other, and the client can be used."""
        super().__init__(above)
        if above is None:
            self.setWindowFlags(Qt.Window | Qt.WindowTitleHint | Qt.WindowSystemMenuHint |
                                Qt.WindowMinimizeButtonHint | Qt.WindowCloseButtonHint)
            self.setAttribute(Qt.WA_QuitOnClose, False)
        self._client, self._titles = window, titles
        self.kind = self.KIND       # what is installed now
        self.setWindowTitle(self.TITLE)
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
        about = QLabel(self.ABOUT)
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
        self.cancel_button = CancelButton(
            self.WHAT, lambda: (self.server, self.kind, self.server_box.currentText()), self._ask_log)
        self.cancel_button.says.connect(self._say_and_keep)
        self.close_button = QPushButton("Close")
        self.close_button.setAutoDefault(False)
        self.close_button.setProperty("quiet", True)
        self.close_button.clicked.connect(self.reject)
        self.doing.connect(self._show_doing)

        top, bottom = QHBoxLayout(), QHBoxLayout()
        self.buttons = bottom
        top.addWidget(QLabel("Install it on:"))
        top.addWidget(self.server_box, 1)
        bottom.addWidget(self.cancel_button)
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
        light_fields(self)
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

    # ------------------------------------------------- what the programs differ in

    def already_there(self, server: str) -> str:
        """In the background, before the check: what to say when there is
        nothing to install, else "" """
        return ""

    @classmethod
    def open_for(cls, client, server: str) -> None:
        """Its window, for this server"""
        raise NotImplementedError

    @classmethod
    def ended_behind(cls, client, server: str, good: bool) -> None:
        """It ended while no window showed it."""

    @classmethod
    def after(cls, client, server: str) -> None:
        """The button of the message at the end was pressed."""

    @classmethod
    def done_text(cls, log: str) -> str:
        raise NotImplementedError

    @classmethod
    def cancelled_text(cls, kind: str, log: str) -> str:
        return f"Cancelled. The install of {cls.WHAT} did not finish."

    @classmethod
    def end(cls, kind: str, said: Dict[str, Any]) -> End:
        """How it ended, in the words for the user"""
        if said.get("cancelled"):
            return End(False, cls.cancelled_text(kind, str(said.get("log") or "")), "note", True)
        log = str(said.get("log") or "")
        reason = install_reason(log, kind.upper())
        if said.get("return_code") != 0:
            return End(False, tc.sentence(reason or "The install failed: its log says why"), "bad")
        return End(True, f"{cls.done_text(log)} {tc.sentence(reason) if reason else ''}".strip(),
                   "warn" if reason else "ok")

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
            for kind in filter(None, (self.THEN, self.KIND)):
                if (tc.ask(server, log_path(kind)).data or {}).get("running"):
                    return kind, "", None
            there = self.already_there(server)
            return "", there, None if there else \
                tc.ask(server, f"/api/admin/install_checks/{self.KIND}?fresh=1", seconds=120)
        self._in_turn(work, self._checked)

    def _checked(self, answers, error) -> None:
        running, there, checks = answers or ("", "", None)
        if running:
            self._follow("An install runs on this server already. This is its log.", running)
            return
        if there:
            self._say(there, "ok")
            self._show_step("close", self.DONE)
            return
        why = str(error) if error else checks.error
        if why:
            self._say(OLDER if checks and checks.code == 404 else
                      login_problem(checks.code, why) if checks and checks.code in (401, 403)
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
            self._say(self.READY)
            self._show_step("install", "Install")
        elif all(r.get("can_bring") for r in stops):
            self._say(self.NO_INTERNET)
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
        if not on:
            self.cancel_button.over()

    def _show_doing(self, what: str, percent: int) -> None:
        if what:
            self._say(what + "…")
        if percent >= 0:
            self.progress.setRange(0, 100)
            self.progress.setValue(percent)

    def _bring(self) -> None:
        raise NotImplementedError

    def _install(self) -> None:
        self._working(True)
        self.progress.setRange(0, 0)
        self._say("Starts the install…")
        server = self.server
        self._in_turn(lambda: tc.ask(server, f"/api/admin/install_tool/{self.KIND}", {}, seconds=30),
                      self._started)

    def _started(self, answer, error) -> None:
        why = str(error) if error else answer.error
        if why:
            self._working(False)
            self._say(login_problem(answer.code, why) if answer and answer.code in (401, 403)
                      else tc.sentence(why), "bad")
            self._show_step("install", "Try Again")
            return
        self._follow(self.STARTS, self.KIND)

    # --------------------------------------------------------------- to follow it

    def _follow(self, what: str, kind: str) -> None:
        self.kind = kind
        what += " You can go on working, or close this window: netgen tells you when it is ready."
        self._working(True)
        self.progress.setRange(0, 0)
        self._say(what)
        self._reader.reset()
        self._shown = self._missed = 0
        self.log.clear()
        self.checks_area.hide()
        self.log.show()
        self._following = what
        self.cancel_button.begin()
        self._timer.start()
        self._ask_log()

    def _say_and_keep(self, text: str, kind: str) -> None:
        if kind == "warn":
            self._following = text      # also after the next answer
        self._say(text, kind)

    def _ask_log(self) -> None:
        if self._asks_log:
            return
        self._asks_log = True
        server = self.server
        path = log_path(self.kind)
        self._in_turn(lambda: tc.ask(server, path), self._read_log)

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
        cancels = self.cancel_button.look(answer.data)
        if cancels:
            self._say(cancels)
        percent = percent_of(answer.data.get("log")) if answer.data.get("running") else None
        self.progress.setRange(0, 0 if percent is None else 100)
        if percent is not None:
            self.progress.setValue(percent)
        if not answer.data.get("running"):
            if answer.data.get("return_code") == 0 and answer.data.get("then"):
                self.kind, self._shown = answer.data["then"], 0
                self._reader.reset()
                return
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
        end = self.end(self.kind, said)
        self._working(False)
        self._say(end.text, end.tone)
        if not end.good:
            self._show_step("check", "Install Again…" if end.cancelled else "Check Again")
            return
        self.installed = True
        self.close_button.hide()
        self._show_step("close", self.DONE)

    def done(self, result: int) -> None:
        """An install that runs goes on on the server, and the status bar shows
        it. A download through this computer ends."""
        self._stop.set()
        if self._timer.isActive():
            self._timer.stop()
            watch_of(self._client).follow(type(self), self.server, self.kind, self._titles.get(self.server, ""))
        super().done(result)


def open_install(client, kind, servers: List[str], titles: Dict[str, str], first: str,
                 closed: Callable[[ToolInstallDialog, bool], None], above=None) -> None:
    """The window of an install, one for each program. closed(window, True when
    its last button was pressed) comes afterwards."""
    windows = client.__dict__.setdefault("_tool_installs", {})
    window = windows.get(kind.KIND)
    if window is None:
        watch_of(client).leave(kind, first)     # the window shows it itself
        window = windows[kind.KIND] = kind(client, servers, titles, first, above)

        def over(result: int) -> None:
            windows.pop(kind.KIND, None)
            closed(window, result == QDialog.Accepted)
            window.deleteLater()
        window.finished.connect(over)
        if above is not None:
            window.exec_()
            return
    window.setWindowState(window.windowState() & ~Qt.WindowMinimized)
    window.show()
    window.raise_()
    window.activateWindow()


class _Watched:
    def __init__(self, dialog, server: str, kind: str, name: str):
        self.dialog, self.server, self.kind, self.name = dialog, server, kind, name
        self.asks, self.missed, self.chip = False, 0, None


class InstallWatch(QObject):
    """The installs that run on servers while no window shows them"""
    EVERY, GIVE_UP = 3000, 200          # ms; so many times without an answer

    def __init__(self, client):
        super().__init__(client)
        self.client = client
        self.watched: Dict[tuple, _Watched] = {}
        self._timer = QTimer(self)
        self._timer.setInterval(self.EVERY)
        self._timer.timeout.connect(self._ask)

    def follow(self, dialog, server: str, kind: str = "", name: str = "") -> None:
        """dialog: the class of its window"""
        if (dialog.KIND, server) in self.watched:
            return
        one = _Watched(dialog, server, kind or dialog.KIND, name or server)
        self.watched[dialog.KIND, server] = one
        one.chip = QPushButton(self.client)
        one.chip.setFlat(True)
        one.chip.setCursor(Qt.PointingHandCursor)
        one.chip.setToolTip("Show the install. It can be cancelled there.")
        one.chip.clicked.connect(lambda _on=False: dialog.open_for(self.client, server))
        self._show(one, None)
        self.client.statusBar().addPermanentWidget(one.chip)
        self._timer.start()
        self._ask()

    def leave(self, dialog, server: str) -> None:
        one = self.watched.pop((dialog.KIND, server), None)
        if one is not None:
            self.client.statusBar().removeWidget(one.chip)
            one.chip.deleteLater()
        if not self.watched:
            self._timer.stop()

    def stop(self) -> None:
        self._timer.stop()
        self.watched.clear()

    @staticmethod
    def _show(one: _Watched, percent: Optional[int], cancels: bool = False) -> None:
        if cancels:
            one.chip.setText(f"Cancelling the install of {one.dialog.WHAT} on {one.name}…")
            return
        what = f"{one.dialog.THEN_WHAT} " if one.kind == one.dialog.THEN else ""
        one.chip.setText(f"Installing {one.dialog.WHAT} on {one.name}" +
                         ("…" if percent is None else f": {what}{percent} %"))

    def _ask(self) -> None:
        for key, one in list(self.watched.items()):
            if one.asks:
                continue
            one.asks = True
            in_background(self.client, lambda s=one.server, k=one.kind: tc.ask(s, log_path(k)),
                          lambda answer, error, key=key, one=one: self._read(key, one, answer, error))

    def _read(self, key, one: _Watched, answer, error) -> None:
        one.asks = False
        if self.watched.get(key) is not one:
            return
        if error or answer.error:
            one.missed += 1
            if one.missed >= self.GIVE_UP:
                self._over(one, End(False, f"The server has not answered for 10 minutes: {error or answer.error}. "
                                           "The install may go on there.", "bad"))
            return
        one.missed, said = 0, answer.data
        if said.get("running"):
            self._show(one, percent_of(said.get("log")), bool(said.get("cancelling")))
        elif said.get("return_code") == 0 and said.get("then"):
            one.kind = said["then"]
        else:
            self._over(one, one.dialog.end(one.kind, said))

    def _over(self, one: _Watched, end: End) -> None:
        self.leave(one.dialog, one.server)
        one.dialog.ended_behind(self.client, one.server, end.good)
        if end.cancelled:       # the user knows it
            self.client.statusBar().showMessage(f"{one.name}: {end.text}", 15000)
            return
        # Not modal: the user is in the middle of something else.
        box = QMessageBox(QMessageBox.Information if end.good else QMessageBox.Warning, one.dialog.WHAT,
                          f"{one.name}: {end.text}", QMessageBox.NoButton, self.client)
        box.setTextInteractionFlags(Qt.TextSelectableByMouse)
        box.setAttribute(Qt.WA_DeleteOnClose)
        box.setWindowModality(Qt.NonModal)
        more = box.addButton(one.dialog.DONE if end.good else "Try Again…", QMessageBox.AcceptRole)
        if end.good and one.dialog.DONE == "Done":
            box.setEscapeButton(more)
        else:
            box.addButton(QMessageBox.Close)
        more.clicked.connect(lambda _on=False: one.dialog.after(self.client, one.server) if end.good
                             else one.dialog.open_for(self.client, one.server))
        box.show()
        QApplication.alert(self.client)


def watch_of(client) -> InstallWatch:
    watch = client.__dict__.get("_install_watch")
    if watch is None:
        watch = client._install_watch = InstallWatch(client)
    return watch
