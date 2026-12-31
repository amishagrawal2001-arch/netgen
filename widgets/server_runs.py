"""Several servers in the Install / Upgrade Server window: a run for each one
(its worker, its log, its questions, how it ended), the list of them, and the
window in which servers are picked."""
from __future__ import annotations

import re
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

import requests
from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QBrush, QColor
from PyQt5.QtWidgets import (
    QAbstractItemView, QDialog, QHBoxLayout, QHeaderView, QLabel, QPlainTextEdit, QPushButton, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout)

from utils import install_log, server_probe
from utils.devices_tab_background import in_background
from widgets.dpdk_cards import color

INSTALL, UPGRADE, TEST = "install", "upgrade", "test"


# --------------------------------------------------------- what the user has typed

def split_names(text: str) -> List[str]:
    """"lab-1, lab-2 lab-3" as a list, each one once. A label behind a name of
    the drop-down list ("lab-1  —  in the rack") is not part of it."""
    text = re.sub(r"\s+—\s[^,;\n]*", " ", text or "")
    return list(dict.fromkeys(name for name in re.split(r"[\s,;]+", text) if name))


def _parts(name: str) -> Tuple[str, str]:
    """(host, port) of what was typed: a name, an address, or a URL"""
    place = re.sub(r"^https?://", "", name.strip(), flags=re.I).split("/")[0]
    found = re.fullmatch(r"\[(.+)\](?::(\d+))?|([^:]+):(\d+)", place)
    if not found:
        return place, ""
    return found[1] or found[3], found[2] or found[4] or ""


def host_of(name: str) -> str:
    """"lab-1" of "http://lab-1:5050/", which is also what SSH needs"""
    return _parts(name)[0]


def url_of(name: str) -> str:
    """The address of a server for which only its name was typed"""
    if "://" in name:
        return name.rstrip("/")
    host, port = _parts(name)
    return f"http://{f'[{host}]' if ':' in host else host}:{port or 5050}"


def name_of(name: str) -> str:
    """For the user: without the port that every netgen server has"""
    host, port = _parts(name)
    return host if port in ("", "5050") else f"{host}:{port}"


# --------------------------------------------------------------------- the runs

class Result(NamedTuple):
    kind: str           # "information", "warning", "critical", "" when the user cancelled it
    title: str
    text: str
    short: str          # in one line
    good: bool


class Batch:
    """The runs that were started with one click. Several of them get one
    question before they start, and one message when all are over."""

    def __init__(self, what: str, hosts: List[str]):
        self.what = what                    # INSTALL, UPGRADE or TEST
        self.runs = [Run(host, self) for host in hosts]
        self.asked = self.told = False
        self.package: Any = None            # the download that they share

    @property
    def several(self) -> bool:
        return len(self.runs) > 1

    def summary(self) -> Tuple[str, str, str]:
        """(kind, title, text) of the message at the end"""
        total, good = len(self.runs), sum(run.result.good for run in self.runs)
        kinds = {run.result.kind for run in self.runs}
        kind = next(k for k in ("critical", "warning", "information", "") if k in kinds) or "information"
        title, one, more = {
            INSTALL: ("Install", "has netgen now", "have netgen now"),
            UPGRADE: ("Upgrade", "runs the new version now", "run the new version now"),
            TEST: ("Test Connection", "is ready for Install", "are ready for Install")}[self.what]
        lead = (f"All {total} servers {more}." if good == total else
                f"None of the {total} servers {one}." if not good else
                f"{good} of {total} servers {more if good > 1 else one}.")
        same: Dict[str, List[Run]] = {}
        for run in self.runs:
            same.setdefault(run.result.short, []).append(run)
        if len(same) == 1 and not good:
            return kind, title, f"{lead}\n\n{self.runs[0].result.text}"
        lines = [f"{', '.join(run.name for run in runs)}: {short}" for short, runs in same.items()]
        return kind, title, "\n\n".join([lead, *lines, "Click a server in the list to see its log."])


class Run:
    """An install or upgrade of one server. The window works with one run at a
    time: the one that is shown, or the one whose worker has something to say."""

    def __init__(self, host: str = "", batch: Optional[Batch] = None):
        self.host, self.batch = host, batch
        self.status = "Ready."
        self.lines: List[Tuple[str, str]] = []
        self.reader = install_log.Reader()      # splits the stream into lines, keeps what a box quotes
        self.worker = None
        # The worker whose result was told: its thread may need a moment more.
        self.told_worker = None
        self.stopped_worker = None              # by the user. It may need a while to end.
        self.stopping: Optional[tuple] = None   # closing: (worker told to stop, was it still fetching)
        self.installing = self.upgrading = False
        # Install was clicked and waits for the answers about the server and the
        # newest release: what was filled in, and the answers so far.
        self.pending_install: Optional[dict] = None
        self.pending_test: Optional[dict] = None    # the same for Test Connection
        self.check = None                       # the one that counts
        self.ready: Optional[tuple] = None      # (plan, state): waits for the answer for the whole batch
        self.question: Optional[QDialog] = None
        self.plan: Optional[server_probe.Plan] = None           # what the install was asked to do
        self.before: Optional[server_probe.ServerState] = None  # what was on the server before
        self.pending_upgrade: Dict[str, Any] = {}
        self.http_broken = False
        self.http_broken_reason = ""
        self.result: Optional[Result] = None

    @property
    def name(self) -> str:
        return name_of(self.host)

    @property
    def key(self) -> str:
        return self.name.lower()

    @property
    def state(self) -> str:
        """For the list"""
        return self.result.short if self.result is not None else self.status

    def busy_worker(self):
        """The one that is at work and has not told its result yet"""
        worker = self.worker
        busy = worker is not None and worker.isRunning() and worker is not self.told_worker
        return worker if busy else None

    def active(self) -> bool:
        """The user can't start this server again meanwhile."""
        return bool(self.busy_worker() or self.pending_install or self.pending_test or self.question)

    def tone(self) -> str:
        if self.result is not None:
            return {"information": "ok", "warning": "warn", "critical": "bad"}.get(self.result.kind, "note")
        return "busy" if self.active() else "note"


class RunList(QTreeWidget):
    """One line for each server. There only when there are several."""
    chosen = pyqtSignal(object)     # the Run to show
    MOST_ROWS = 5

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setHeaderLabels(["Server", "State"])
        self.setRootIsDecorated(False)
        self.setUniformRowHeights(True)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setAllColumnsShowFocus(True)
        self.header().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.header().setStretchLastSection(True)
        self._runs: List[Run] = []
        self._draws = False
        self.currentItemChanged.connect(self._changed)
        self.hide()

    def draw(self, runs: List[Run], shown: Run) -> None:
        self._draws = True
        if runs != self._runs:
            self._runs = list(runs)
            self.clear()
            for run in runs:
                self.addTopLevelItem(QTreeWidgetItem([run.name, ""]))
            rows, high = min(len(runs), self.MOST_ROWS), max(self.sizeHintForRow(0), 18)
            self.setFixedHeight(self.header().sizeHint().height() + rows * high + 2 * self.frameWidth() + 2)
            self.setVisible(len(runs) > 1)
        for row, run in enumerate(runs):
            item = self.topLevelItem(row)
            item.setText(1, run.state)
            item.setToolTip(1, run.state)
            item.setForeground(1, QBrush(QColor(color(run.tone(), self))))
            if run is shown:
                self.setCurrentItem(item)
        self._draws = False

    def _changed(self, item, _before) -> None:
        if not self._draws and item is not None:
            self.chosen.emit(self._runs[self.indexOfTopLevelItem(item)])


# ------------------------------------------------------------- to pick several

class PickServers(QDialog):
    """Which servers? Those that the client knows can be ticked, others typed."""

    def __init__(self, known: List[Tuple[str, str]], chosen: List[str], what: str, newest: str = "", parent=None):
        """known: (address, name for the user). newest: the version an upgrade
        brings, "" when that is not known."""
        super().__init__(parent)
        self.setWindowTitle("Upgrade Several Servers" if what == UPGRADE else "Install on Several Servers")
        self.setWindowModality(Qt.WindowModal)
        self._what, self._newest = what, newest
        about = QLabel("They are upgraded side by side, each with its own log." if what == UPGRADE else
                       "netgen is installed on them side by side, each with its own log. They all need the same "
                       "user, and the same password or key.")
        about.setWordWrap(True)
        self.list = QTreeWidget()
        self.list.setHeaderLabels(["", "Server", "netgen now"])
        self.list.setRootIsDecorated(False)
        self.list.setSelectionMode(QAbstractItemView.NoSelection)
        self.list.header().setMinimumSectionSize(10)
        for column in (0, 1):
            self.list.header().setSectionResizeMode(column, QHeaderView.ResizeToContents)
        self._older: List[QTreeWidgetItem] = []
        ticked = {name_of(name).lower(): name for name in chosen}
        for address, name in known:
            item = QTreeWidgetItem(["", name, "…"])
            item.setData(0, Qt.UserRole, address)
            item.setCheckState(0, Qt.Checked if ticked.pop(name_of(address).lower(), None) else Qt.Unchecked)
            self.list.addTopLevelItem(item)
            in_background(self, lambda a=address: self._version(url_of(a)),
                          lambda runs, _error, i=item: self._show_version(i, runs))
        self.list.setVisible(bool(known))
        self.older_button = QPushButton("Select the Older Ones" if what == UPGRADE else "Select All")
        self.older_button.setAutoDefault(False)
        self.older_button.clicked.connect(lambda _c=False: self._tick())
        self.older_button.setVisible(bool(known))
        self.others = QPlainTextEdit("\n".join(ticked.values()))
        self.others.setPlaceholderText("lab-1, lab-2, 192.0.2.10")
        self.others.setTabChangesFocus(True)
        self.others.setFixedHeight(3 * self.others.fontMetrics().lineSpacing() + 16)
        self.ok = QPushButton("OK")
        self.ok.setDefault(True)
        self.ok.clicked.connect(self.accept)
        cancel = QPushButton("Cancel")
        cancel.setAutoDefault(False)
        cancel.clicked.connect(self.reject)
        buttons = QHBoxLayout()
        buttons.addWidget(self.older_button)
        buttons.addStretch(1)
        buttons.addWidget(cancel)
        buttons.addWidget(self.ok)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.addWidget(about)
        layout.addWidget(self.list, 1)
        layout.addWidget(QLabel("Others, separated by commas or one in each line:" if known else
                                "Their names or addresses, separated by commas or one in each line:"))
        layout.addWidget(self.others)
        layout.addLayout(buttons)
        self.resize(560, 420 if known else 220)
        self.others.textChanged.connect(self._count)
        self.list.itemChanged.connect(lambda _item, column: None if column else self._count())
        self._count()

    @staticmethod
    def _version(url: str) -> str:
        """What the server runs, "" when it does not answer"""
        try:
            body = requests.get(f"{url}/api/health", timeout=5).json()
            return str(body.get("running_version") or body.get("netgen_version") or "")
        except (requests.RequestException, ValueError, AttributeError):
            return ""

    def _show_version(self, item: QTreeWidgetItem, runs: Optional[str]) -> None:
        text, tone = runs or "Does not answer", "note"
        if runs and server_probe.is_older(runs, self._newest):
            text, tone = f"{runs}, the newest is {self._newest}", "warn"
            self._older.append(item)
        elif runs and runs == self._newest:
            text, tone = f"{runs}, the newest", "ok"
        elif runs and not self._newest:
            self._older.append(item)        # it is not known
        item.setText(2, text)
        item.setForeground(2, QBrush(QColor(color(tone, self))))

    def _tick(self) -> None:
        for row in range(self.list.topLevelItemCount()):
            item = self.list.topLevelItem(row)
            item.setCheckState(0, Qt.Checked if self._what == INSTALL or any(item is o for o in self._older)
                               else Qt.Unchecked)

    def names(self) -> List[str]:
        items = [self.list.topLevelItem(row) for row in range(self.list.topLevelItemCount())]
        known = [i.data(0, Qt.UserRole) for i in items if i.checkState(0) == Qt.Checked]
        return split_names(", ".join([*known, self.others.toPlainText()]))

    def _count(self) -> None:
        count = len(self.names())
        self.ok.setText(f"Take {count} Servers" if count > 1 else "Take 1 Server" if count else "OK")
        self.ok.setEnabled(bool(count))
