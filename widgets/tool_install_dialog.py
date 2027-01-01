"""Install a program on netgen servers from the client, on one or on several
at once: what a server needs is checked first, then the log of its install is
shown. The servers do it, so the client can be used meanwhile. When the window
is closed the status bar shows how far they are, and a message says how it
ended (InstallWatch)."""
from __future__ import annotations

import html
import re
import threading
import time
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

from PyQt5.QtCore import QEvent, QObject, QTimer, Qt, pyqtSignal
from PyQt5.QtGui import QBrush, QColor
from PyQt5.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QHBoxLayout, QHeaderView, QLabel, QMessageBox, QProgressBar,
    QPushButton, QStackedWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from utils import telemetry_client as tc
from utils.devices_tab_background import in_background
from utils.dpdk_orchestrator import install_reason
from utils.install_log import Reader
from utils.server_errors import login_problem
from utils.server_release import DownloadStopped
from widgets.ai_style import light_fields
from widgets.dpdk_cards import checks_html, color, colored
from widgets.install_log_view import InstallLogView
from widgets.scroll_body import in_scroll_area

CANT_CANCEL = ("This server runs an older netgen, which can't cancel an install. Upgrade it first: "
               "Install → Install / Upgrade Server…, tab Upgrade running server.")
OLDER = "This server runs an older netgen, which can't install this from here. Upgrade it first."
STILL = 180         # seconds without a new line in the log of an older server
NO_NEWS = ("Nothing new for {} minutes. This server runs an older netgen: its install waits very long for a download "
           "that stands still. You can upgrade the server now (Install → Install / Upgrade Server…). After that the "
           "install can be cancelled here, and started again.")


class End(NamedTuple):
    good: bool
    text: str
    tone: str       # "ok", "warn", "bad", "note"
    cancelled: bool = False


class Stand(NamedTuple):
    """What a server has of it already"""
    there: bool                     # there is nothing to install
    short: str = "Not installed"    # for the list of the servers
    text: str = ""                  # for the user, "" for what the window says anyway
    ready: str = "Ready to install"     # for the list, when it can be installed there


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


class InstallPage(QWidget):
    """One server in the window: what was checked there, the log of its
    install, how far it is and how it ended"""
    changed = pyqtSignal()              # what the list and the buttons show
    doing = pyqtSignal(str, int)        # from the thread: (what, percent)
    _one_brings = threading.Lock()      # this computer brings files to one server at a time

    def __init__(self, dialog: "ToolInstallDialog", server: str, name: str):
        super().__init__(dialog)
        self.dialog, self.server, self.name = dialog, server, name
        self.kind = dialog.KIND         # what is installed now
        self.ticked = False             # the user wants it on this server
        self.installed = self.working = False
        # What the button does: "check", "bring", "install", "upgrade", "close". "" while the
        # server is asked or works, "later" as long as nobody wants to know whether it can.
        self.step, self.step_name = "", "Install"
        self.short, self.tone = "", "note"      # its line in the list
        self._stop = threading.Event()
        self._reader, self._shown = Reader(), 0
        self._turn = 0                  # an answer to an earlier question is not for this one
        self._missed = 0
        self._asks_log = False
        self._following = ""
        self._moved = 0.0               # when its log had something new
        self._waits_long = False        # the script of its netgen does not see that a download stands still
        self.looked = 0.0               # when the server was asked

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
        self.cancel_button = CancelButton(dialog.WHAT, lambda: (self.server, self.kind, self.name), self._ask_log)
        self.cancel_button.says.connect(self._say_and_keep)
        # The files come through this computer: the server knows of no install yet.
        self.stop_button = QPushButton("Cancel Install")
        self.stop_button.clicked.connect(lambda _c=False: self._stop_bringing())
        # For this server alone, while the button below is for others.
        self.again = QPushButton()
        self.again.clicked.connect(lambda _c=False: dialog.do(self))
        for button in (self.stop_button, self.again):
            button.setAutoDefault(False)
            button.setProperty("quiet", True)
            button.hide()
        self.doing.connect(self._show_doing)
        self._timer = QTimer(self)
        self._timer.setInterval(1500)
        self._timer.timeout.connect(self._ask_log)

        bottom = QHBoxLayout()
        bottom.addWidget(self.status, 1)
        for button in (self.again, self.stop_button, self.cancel_button):
            bottom.addWidget(button, 0, Qt.AlignTop)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.checks_area, 1)
        layout.addWidget(self.log, 1)
        layout.addWidget(self.progress)
        layout.addLayout(bottom)

    def _say(self, text: str, kind: str = "note") -> None:
        self.status.setText(colored(kind, html.escape(text), self))

    def _in_turn(self, work, then) -> None:
        """then(answer, error), but not when the server was asked anew meanwhile"""
        turn = self._turn
        in_background(self.dialog, work, lambda answer, error:
                      then(answer, error) if turn == self._turn else None)

    def _stands(self, step: str, name: str, short: str, tone: str = "note") -> None:
        self.step, self.step_name = step, name
        self.short, self.tone = short, tone
        self.changed.emit()

    # ----------------------------------------------------------------- to check

    def look(self, full: bool) -> None:
        """What the server has, and with full whether it can be installed there"""
        self._turn += 1
        self._asks_log = False
        self.looked = time.monotonic()
        self.log.hide()
        self.checks_area.show()
        self.checks.clear()
        self._say("Checks the server: internet, disk space, port…" if full else "Asks the server…")
        self._stands("", "Install", "Asks the server…")
        server, dialog = self.server, self.dialog

        def work() -> Tuple[str, Any, Any]:
            waits_long = False
            for kind in filter(None, (dialog.THEN, dialog.KIND)):
                said = tc.ask(server, log_path(kind))
                if not said.code and said.error:
                    return "away", said, None
                # It has no install of its own for the second part yet.
                waits_long = waits_long or (kind == dialog.THEN and said.code == 404)
                if (said.data or {}).get("running"):
                    return "runs", kind, waits_long
            stand = dialog.stands(server)
            if stand.there:
                return "there", stand, None
            older = waits_long and dialog.too_old(server)
            if older or not full:
                return "older" if older else "later", stand, older
            return "checked", stand, tc.ask(server, f"/api/admin/install_checks/{dialog.KIND}?fresh=1", seconds=120)
        self._in_turn(work, self._looked)

    def _looked(self, found, error) -> None:
        what, said, checks = found or ("away", None, None)
        if what == "runs":
            self._waits_long = checks
            self._follow("An install runs on this server already. This is its log.", said)
        elif what == "there":
            self.ticked = False
            self._say(said.text or f"{self.dialog.WHAT} is on this server already.", "ok")
            self._stands("close", self.dialog.DONE, said.short, "ok")
        elif what == "older":
            self._older(checks)
        elif what == "later":
            self._stands("later", "Install", said.short)
        elif what == "away":
            self._say(tc.sentence(str(error) if error else said.error), "bad")
            self._stands("check", "Check Again", "Does not answer", "bad")
        else:
            self._checked(said, checks)

    def _older(self, text: str) -> None:
        self.ticked = False
        self._say(text, "warn")
        self._stands("upgrade", "Upgrade This Server…", "Older netgen, upgrade it first", "warn")

    def _checked(self, stand: Stand, checks) -> None:
        if checks.error:
            if checks.code == 404:
                self._older(OLDER)
                return
            self._say(login_problem(checks.code, checks.error) if checks.code in (401, 403)
                      else tc.sentence(checks.error), "bad")
            self._stands("check", "Check Again", "Could not be checked", "bad")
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
            self._say(stand.text or self.dialog.READY)
            self._stands("install", "Install", stand.ready, "ok")
        elif all(r.get("can_bring") for r in stops):
            self._say(self.dialog.NO_INTERNET)
            self._stands("bring", "Download and Install", "Ready, through this computer", "ok")
        else:
            self._say("Fix this on the server first.", "bad")
            self._stands("check", "Check Again", "Something is missing", "bad")

    # --------------------------------------------------------------- to install

    def go(self) -> None:
        if self.step == "check":
            self.ticked = True
            self.look(True)
        elif self.step == "bring":
            self._bring()
        elif self.step == "install":
            self._install()

    def _working(self, on: bool) -> None:
        self.working = on
        self.progress.setVisible(on)
        if not on:
            self.cancel_button.over()

    def _show_doing(self, what: str, percent: int) -> None:
        if self._stop.is_set():
            return          # what comes after the click is of no interest
        if what:
            self._say(what + "…")
        if percent >= 0:
            self.progress.setRange(0, 100)
            self.progress.setValue(percent)
            self._stands("", "Install", f"Copies the files: {percent} %", "busy")

    def _bring(self) -> None:
        """It has no internet: the files come through this computer."""
        self._working(True)
        self._stop.clear()
        self.stop_button.show()
        self._show_doing("Waits until the files are on the other server", 0)
        server, dialog = self.server, self.dialog

        def work():
            while not self._one_brings.acquire(timeout=.2):
                if self._stop.is_set():
                    raise DownloadStopped()
            try:
                dialog.bring(server, lambda what: self.doing.emit(what, -1),
                             lambda percent: self.doing.emit("", percent), self._stop.is_set)
            finally:
                self._one_brings.release()
        self._in_turn(work, self._brought)

    def _stop_bringing(self) -> None:
        self._stop.set()
        self.stop_button.hide()
        self._say("Cancels the install…")

    def _brought(self, _answer, error) -> None:
        self._stop.clear()
        self.stop_button.hide()
        if error is None:
            self._install()
            return
        self._working(False)
        if isinstance(error, DownloadStopped):
            self._say("Cancelled. Nothing was installed.")
            self._stands("bring", "Download and Install", "Cancelled")
            return
        self._say(str(error), "bad")
        self._stands("bring", "Try Again", "The files did not come", "bad")

    def _install(self) -> None:
        self._working(True)
        self.progress.setRange(0, 0)
        self._say("Starts the install…")
        self._stands("", "Install", "Starts…", "busy")
        self._in_turn(lambda: tc.ask(self.server, f"/api/admin/install_tool/{self.dialog.KIND}", {}, seconds=30),
                      self._started)

    def _started(self, answer, error) -> None:
        why = str(error) if error else answer.error
        if why:
            self._working(False)
            self._say(login_problem(answer.code, why) if answer and answer.code in (401, 403)
                      else tc.sentence(why), "bad")
            self._stands("install", "Try Again", "Did not start", "bad")
            return
        self._follow(self.dialog.STARTS, self.dialog.KIND)

    # --------------------------------------------------------------- to follow it

    def _follow(self, what: str, kind: str) -> None:
        self.kind = kind
        what += " You can go on working, or close this window: netgen tells you when it is ready."
        self._working(True)
        self.progress.setRange(0, 0)
        self._say(what)
        self._reader.reset()
        self._shown = self._missed = 0
        self._moved = time.monotonic()
        self.log.clear()
        self.checks_area.hide()
        self.log.show()
        self._following = what
        self.cancel_button.begin()
        self._timer.start()
        self._stands("", "Install", "Installing…", "busy")
        self._ask_log()

    def _say_and_keep(self, text: str, kind: str) -> None:
        if kind == "warn":
            self._following = text      # also after the next answer
        self._say(text, kind)

    def _ask_log(self) -> None:
        if self._asks_log:
            return
        self._asks_log = True
        path = log_path(self.kind)
        self._in_turn(lambda: tc.ask(self.server, path), self._read_log)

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
        said = answer.data
        if self._missed:
            self._missed = 0
            self._say(self._following)
        self._add_log(said)
        cancels = self.cancel_button.look(said)
        if cancels:
            self._say(cancels)
        elif said.get("running") and self._waits_long and time.monotonic() - self._moved > STILL:
            self._say_and_keep(NO_NEWS.format(int((time.monotonic() - self._moved) // 60)), "warn")
        percent = percent_of(said.get("log")) if said.get("running") else None
        self.progress.setRange(0, 0 if percent is None else 100)
        if percent is not None:
            self.progress.setValue(percent)
        if said.get("running"):
            what = "Cancelling" if cancels else "Installing"
            self._stands("", "Install", f"{what}…" if cancels or percent is None else f"{what}: {percent} %", "busy")
            return
        if said.get("return_code") == 0 and said.get("then"):
            self.kind, self._shown = said["then"], 0
            self._reader.reset()
            return
        self._timer.stop()
        self._ended(said)

    def _add_log(self, said: Dict[str, Any]) -> None:
        text = said.get("log") or ""
        if len(text) != self._shown:
            self._moved = time.monotonic()
        if len(text) < self._shown:         # another log
            self._shown = 0
        new, self._shown = text[self._shown:], len(text)
        if not said.get("running") and not new.endswith("\n"):
            new += "\n"
        self.log.add_lines([line for line in self._reader.feed(new) if line[0].strip()])

    def _ended(self, said: Dict[str, Any]) -> None:
        end = self.dialog.end(self.kind, said)
        self._working(False)
        self._say(end.text, end.tone)
        if not end.good:
            self._stands("check", *(("Install Again…", "Cancelled") if end.cancelled else
                                    ("Check Again", "Failed", "bad")))
            return
        self.installed, self.ticked = True, False
        self._stands("close", self.dialog.DONE, "Installed", end.tone)

    def leave(self) -> None:
        """The window closes. An install that runs goes on on the server, and
        the status bar shows it. A download through this computer ends."""
        self._stop.set()
        if self._timer.isActive():
            self._timer.stop()
            self.dialog.watch().follow(type(self.dialog), self.server, self.kind, self.name)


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
    MOST_ROWS = 6       # of the list, more are scrolled

    def __init__(self, window, servers: List[str], titles: Dict[str, str], first: str, above=None):
        """window: the client. above: a window that waits for this one; without
        it this is a window like any other, and the client can be used."""
        super().__init__(above)
        if above is None:
            self.setWindowFlags(Qt.Window | Qt.WindowTitleHint | Qt.WindowSystemMenuHint |
                                Qt.WindowMinimizeButtonHint | Qt.WindowCloseButtonHint)
            self.setAttribute(Qt.WA_QuitOnClose, False)
        self._client = window
        self.setWindowTitle(self.TITLE)
        self.pages: List[InstallPage] = []

        about = QLabel(self.ABOUT)
        about.setWordWrap(True)
        self.where = QLabel()
        self.all_button = QPushButton("Select All")
        self.all_button.setToolTip("Every server on which it can be installed")
        self.all_button.setAutoDefault(False)
        self.all_button.setProperty("quiet", True)
        self.all_button.clicked.connect(lambda _c=False: self._tick_all())
        self.list = QTreeWidget()
        self.list.setHeaderLabels(["", "Server", "State"])
        self.list.setRootIsDecorated(False)
        self.list.setUniformRowHeights(True)
        self.list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.list.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.list.setAllColumnsShowFocus(True)
        self.list.header().setStretchLastSection(True)
        self.list.header().setMinimumSectionSize(10)
        for column in (0, 1):
            self.list.header().setSectionResizeMode(column, QHeaderView.ResizeToContents)
        self.list.currentItemChanged.connect(lambda *_items: self._show_chosen())
        self.list.itemChanged.connect(self._ticked)
        self._draws = False         # the list is changed by this window, not by the user
        self._stack = QStackedWidget()
        self.go = QPushButton("Install")
        self.go.setDefault(True)
        self.go.clicked.connect(lambda _c=False: self._go())
        self.close_button = QPushButton("Close")
        self.close_button.setAutoDefault(False)
        self.close_button.setProperty("quiet", True)
        self.close_button.clicked.connect(self.reject)

        top, bottom = QHBoxLayout(), QHBoxLayout()
        self.buttons = bottom
        top.addWidget(self.where, 1)
        top.addWidget(self.all_button)
        bottom.addStretch(1)
        bottom.addWidget(self.go)
        bottom.addWidget(self.close_button)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.addWidget(about)
        layout.addLayout(top)
        layout.addWidget(self.list)
        layout.addWidget(self._stack, 1)
        layout.addLayout(bottom)
        self.add_servers(servers, titles)
        self.resize(720, 520 + (self.list.height() if len(self.pages) > 1 else 0))
        light_fields(self)
        page = self._page_of(first) or self.pages[0]
        page.ticked = True
        self.show_server(page.server)
        for page in self.pages:
            page.look(page.ticked)

    # ------------------------------------------------------------- the servers

    def add_servers(self, servers: List[str], titles: Dict[str, str]) -> None:
        """Those that are not in the window yet"""
        new = [s for s in servers if self._page_of(s) is None]
        shown = bool(self.pages)
        for server in new:
            page = InstallPage(self, server, titles.get(server, server))
            self.pages.append(page)
            self._stack.addWidget(page)
            self._draws = True
            row = QTreeWidgetItem(["", page.name, ""])
            row.setData(0, Qt.UserRole, server)
            self.list.addTopLevelItem(row)
            self._draws = False
            page.changed.connect(self._draw)
            if shown:
                page.look(False)
        several = len(self.pages) > 1
        self.list.setVisible(several)
        self.all_button.setVisible(several)
        self.where.setText("Install it on:" if several else f"Server: <b>{html.escape(self.pages[0].name)}</b>")
        rows = min(len(self.pages), self.MOST_ROWS)
        high = max(self.list.sizeHintForRow(0), 20)
        self.list.setFixedHeight(self.list.header().sizeHint().height() + rows * high + 2 * self.list.frameWidth() + 2)

    def _page_of(self, server: str) -> Optional[InstallPage]:
        return next((p for p in self.pages if p.server == server), None)

    @property
    def page(self) -> InstallPage:
        """Of the server that is shown"""
        return self._stack.currentWidget()

    server = property(lambda self: self.page.server)
    kind = property(lambda self: self.page.kind)
    checks = property(lambda self: self.page.checks)
    log = property(lambda self: self.page.log)
    progress = property(lambda self: self.page.progress)
    status = property(lambda self: self.page.status)
    cancel_button = property(lambda self: self.page.cancel_button)
    stop_button = property(lambda self: self.page.stop_button)
    # On any of them, by this window
    installed = property(lambda self: any(p.installed for p in self.pages))

    def show_server(self, server: str) -> None:
        for row, page in enumerate(self.pages):
            if page.server == server:
                self.list.setCurrentItem(self.list.topLevelItem(row))
                self._stack.setCurrentWidget(page)
                self._draw()

    def _show_chosen(self) -> None:
        item = self.list.currentItem()
        page = self._page_of(item.data(0, Qt.UserRole)) if item is not None else None
        if page is None or self._draws:
            return
        self._stack.setCurrentWidget(page)
        if page.step == "later":
            page.look(True)         # it says whether it can be installed there
        self._draw()

    def _ticked(self, item: QTreeWidgetItem, column: int) -> None:
        page = self._page_of(item.data(0, Qt.UserRole))
        if self._draws or column or page is None:
            return
        page.ticked = item.checkState(0) == Qt.Checked
        if page.ticked and page.step == "later":
            page.look(True)
        self._draw()

    def _tick_all(self) -> None:
        """All, or none when all are ticked already"""
        can = [p for p in self.pages if self._can_tick(p)]
        on = not all(p.ticked for p in can)
        for page in can:
            page.ticked = on
            if on and page.step == "later":
                page.look(True)
        self._draw()

    @staticmethod
    def _can_tick(page: InstallPage) -> bool:
        return not page.working and page.step in ("", "later", "check", "bring", "install")

    def _draw(self) -> None:
        """The list and the buttons, by what is known of the servers"""
        if self.page is None:
            return
        self._draws = True
        for row, page in enumerate(self.pages):
            item = self.list.topLevelItem(row)
            if item is None:
                continue
            can = self._can_tick(page)
            item.setData(0, Qt.CheckStateRole, (Qt.Checked if page.ticked else Qt.Unchecked) if can else None)
            item.setText(2, page.short)
            item.setForeground(2, QBrush(QColor(color(page.tone, self))))
        self._draws = False
        can = [p for p in self.pages if self._can_tick(p)]
        self.all_button.setEnabled(bool(can))
        self.all_button.setText("Select None" if can and all(p.ticked for p in can) else "Select All")

        page, ready = self.page, self._ready()
        asks = any(p.ticked and not p.step and not p.working for p in self.pages)
        was = self.go.isEnabled()
        # It must be clear when the button is not for the server that is shown.
        self.go.setText(f"Install on {len(ready)} Servers" if len(ready) > 1 else
                        "Install on 1 Server" if ready and page not in ready else page.step_name)
        self.go.setEnabled(not asks and bool(ready or page.step))
        if self.go.isEnabled() and not was and not self.list.hasFocus():
            self.go.setFocus()
        older = sum(p.step == "upgrade" for p in self.pages)
        if older > 1 and page.step == "upgrade" and not ready:
            self.go.setText(f"Upgrade These {older} Servers…")
        for one in self.pages:
            one.again.setText(f"Upgrade These {older} Servers…" if older > 1 and one.step == "upgrade"
                              else one.step_name)
            one.again.setVisible(bool(ready) and one.step in ("check", "upgrade"))
        # At the end one button is enough.
        self.close_button.setVisible(len(self.pages) > 1 or not page.installed)

    def _ready(self) -> List[InstallPage]:
        """Those that the button installs on"""
        return [p for p in self.pages if p.ticked and p.step in ("install", "bring")]

    def _go(self) -> None:
        for page in self._ready() or [self.page]:
            self.do(page)

    def do(self, page: InstallPage) -> None:
        """What the button says, for this server"""
        if page.step == "close":
            self.accept()
        elif page.step == "upgrade":
            if self.isModal():      # the other window could not be used
                self.reject()
            older = [p.server for p in self.pages if p.step == "upgrade" and p is not page]
            self._client.show_install_server_dialog(", ".join([page.server, *older]))
        else:
            page.go()

    # ------------------------------------------------- what the programs differ in

    def stands(self, server: str) -> Stand:
        """In the background, before the check: what the server has already"""
        return Stand(False)

    def too_old(self, server: str) -> str:
        """In the background, for a server that does not know THEN: why it
        can't be installed there before an upgrade, or "" """
        return ""

    def bring(self, server: str, say, percent, stopped) -> None:
        """In the background: bring the files to a server without internet.
        Raises DownloadStopped when stopped() is true."""
        raise NotImplementedError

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
    def cancelled_text(cls, kind: str, said: Dict[str, Any]) -> str:
        return f"Cancelled. The install of {cls.WHAT} did not finish."

    @classmethod
    def end(cls, kind: str, said: Dict[str, Any]) -> End:
        """How it ended, in the words for the user"""
        if said.get("cancelled"):
            return End(False, cls.cancelled_text(kind, said), "note", True)
        log = str(said.get("log") or "")
        reason = install_reason(log, kind.upper())
        if said.get("return_code") != 0:
            return End(False, tc.sentence(reason or "The install failed: its log says why"), "bad")
        return End(True, f"{cls.done_text(log)} {tc.sentence(reason) if reason else ''}".strip(),
                   "warn" if reason else "ok")

    # ------------------------------------------------------------ the window itself

    def watch(self) -> "InstallWatch":
        return watch_of(self._client)

    def event(self, event) -> bool:
        if event.type() == QEvent.WindowActivate:       # back from the upgrade
            for page in self.pages:
                if page.step == "upgrade" and time.monotonic() - page.looked > 5:
                    page.look(page is self.page)
        return super().event(event)

    def done(self, result: int) -> None:
        for page in self.pages:
            page.leave()
        super().done(result)


def open_install(client, kind, servers: List[str], titles: Dict[str, str], first: str,
                 closed: Callable[[ToolInstallDialog, bool], None], above=None) -> None:
    """The window of an install, one for each program. closed(window, True when
    its last button was pressed) comes afterwards."""
    windows = client.__dict__.setdefault("_tool_installs", {})
    window = windows.get(kind.KIND)
    if window is None:
        watch_of(client).leave(kind, servers)       # the window shows them itself
        window = windows[kind.KIND] = kind(client, servers, titles, first, above)

        def over(result: int) -> None:
            windows.pop(kind.KIND, None)
            closed(window, result == QDialog.Accepted)
            window.deleteLater()
        window.finished.connect(over)
        if above is not None:
            window.exec_()
            return
    else:
        window.add_servers(servers, titles)
        window.show_server(first)
    window.setWindowState(window.windowState() & ~Qt.WindowMinimized)
    window.show()
    window.raise_()
    window.activateWindow()


class _Watched:
    def __init__(self, dialog, server: str, kind: str, name: str):
        self.dialog, self.server, self.kind, self.name = dialog, server, kind, name
        self.asks, self.missed = False, 0
        self.percent: Optional[int] = None
        self.cancels = False

    def how_far(self) -> str:
        if self.cancels or self.percent is None:
            return ""
        return f"{self.dialog.THEN_WHAT + ' ' if self.kind == self.dialog.THEN else ''}{self.percent} %"


class InstallWatch(QObject):
    """The installs that run on servers while no window shows them. There is
    one line in the status bar and one message at the end for each program,
    however many servers get it."""
    EVERY, GIVE_UP = 3000, 200          # ms; so many times without an answer

    def __init__(self, client):
        super().__init__(client)
        self.client = client
        self.watched: Dict[tuple, _Watched] = {}
        self._chips: Dict[str, QPushButton] = {}            # by the KIND of the program
        self._ended: Dict[str, List[Tuple[_Watched, End]]] = {}     # while others still run
        self._timer = QTimer(self)
        self._timer.setInterval(self.EVERY)
        self._timer.timeout.connect(self._ask)

    def _of(self, kind: str) -> List[_Watched]:
        return [one for (its, _server), one in self.watched.items() if its == kind]

    def follow(self, dialog, server: str, kind: str = "", name: str = "") -> None:
        """dialog: the class of its window"""
        if (dialog.KIND, server) in self.watched:
            return
        self.watched[dialog.KIND, server] = _Watched(dialog, server, kind or dialog.KIND, name or server)
        if dialog.KIND not in self._chips:
            chip = self._chips[dialog.KIND] = QPushButton(self.client)
            chip.setFlat(True)
            chip.setCursor(Qt.PointingHandCursor)
            chip.clicked.connect(lambda _on=False: dialog.open_for(self.client, self._of(dialog.KIND)[0].server))
            self.client.statusBar().addPermanentWidget(chip)
        self._show(dialog.KIND)
        self._timer.start()
        self._ask()

    def leave(self, dialog, servers: List[str]) -> None:
        """A window shows these now."""
        self._ended.pop(dialog.KIND, None)
        for server in servers:
            self.watched.pop((dialog.KIND, server), None)
        self._show(dialog.KIND)

    def stop(self) -> None:
        self._timer.stop()
        self.watched.clear()

    def _show(self, kind: str) -> None:
        """Its line in the status bar"""
        chip, all_of_it = self._chips.get(kind), self._of(kind)
        if not self.watched:
            self._timer.stop()
        if chip is None:
            return
        if not all_of_it:
            del self._chips[kind]
            self.client.statusBar().removeWidget(chip)
            chip.deleteLater()
            return
        one, what = all_of_it[0], all_of_it[0].dialog.WHAT
        over = len(self._ended.get(kind) or ())
        if len(all_of_it) + over == 1:
            far = one.how_far()
            chip.setText(f"Cancelling the install of {what} on {one.name}…" if one.cancels else
                         f"Installing {what} on {one.name}" + (f": {far}" if far else "…"))
            chip.setToolTip("Show the install. It can be cancelled there.")
            return
        chip.setText(f"Installing {what}: {over} of {len(all_of_it) + over} servers ready")
        chip.setToolTip("\n".join([
            *(f"{w.name}: {'cancelling' if w.cancels else w.how_far() or 'installing'}" for w in all_of_it),
            *(f"{w.name}: {'installed' if end.good else 'cancelled' if end.cancelled else 'failed'}"
              for w, end in self._ended.get(kind) or ()), "", "Show the installs. They can be cancelled there."]))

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
            one.percent, one.cancels = percent_of(said.get("log")), bool(said.get("cancelling"))
            self._show(one.dialog.KIND)
        elif said.get("return_code") == 0 and said.get("then"):
            one.kind = said["then"]
        else:
            self._over(one, one.dialog.end(one.kind, said))

    def _over(self, one: _Watched, end: End) -> None:
        kind = one.dialog.KIND
        self.watched.pop((kind, one.server), None)
        ended = self._ended.setdefault(kind, [])
        ended.append((one, end))
        one.dialog.ended_behind(self.client, one.server, end.good)
        if self._of(kind) or end.cancelled:     # others still run, or the user knows it
            self.client.statusBar().showMessage(f"{one.name}: {end.text}", 15000)
        if not self._of(kind):
            del self._ended[kind]
        self._show(kind)
        if not self._of(kind):
            self._tell(one.dialog, [(w, e) for w, e in ended if not e.cancelled])

    def _tell(self, dialog, ended: List[Tuple[_Watched, End]]) -> None:
        """How it ended on all of them"""
        if not ended:
            return
        bad = [one for one, end in ended if not end.good]
        first = (bad or [one for one, _end in ended])[0]
        lines = [f"{one.name}: {end.text}" for one, end in ended]
        # Not modal: the user is in the middle of something else.
        box = QMessageBox(QMessageBox.Warning if bad else QMessageBox.Information, dialog.WHAT,
                          lines[0] if len(ended) == 1 else
                          f"{dialog.WHAT}: installed on {len(ended) - len(bad)} of {len(ended)} servers.",
                          QMessageBox.NoButton, self.client)
        if len(ended) > 1:
            box.setInformativeText("\n\n".join(lines))
        box.setTextInteractionFlags(Qt.TextSelectableByMouse)
        box.setAttribute(Qt.WA_DeleteOnClose)
        box.setWindowModality(Qt.NonModal)
        more = box.addButton("Try Again…" if bad else dialog.DONE, QMessageBox.AcceptRole)
        if not bad and dialog.DONE == "Done":
            box.setEscapeButton(more)
        else:
            box.addButton(QMessageBox.Close)
        more.clicked.connect(lambda _on=False: dialog.open_for(self.client, first.server) if bad
                             else dialog.after(self.client, first.server))
        box.show()
        QApplication.alert(self.client)


def watch_of(client) -> InstallWatch:
    watch = client.__dict__.get("_install_watch")
    if watch is None:
        watch = client._install_watch = InstallWatch(client)
    return watch
