"""Telemetry tab: the telemetry server on a netgen server, the switches that it
reads, those that were found beside the servers, the telemetry servers of the
user that get everything too, and where the user's own client can query it.
Like devices: what is added runs only after Start. The answers are read by
utils/telemetry_client.py.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (
    QApplication, QComboBox, QFrame, QHBoxLayout, QHeaderView, QLabel, QMenu, QMessageBox,
    QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from utils import telemetry_client as tc
from utils.devices_tab_background import in_background, side_by_side
from utils.server_errors import login_problem
from utils.table_look import add_line, set_table_look
from utils.table_sort_state import capture_sort_state, restore_sort_state
from widgets.l2_emulation_tab import FilterOverlay, StatusLine, chosen_server, server_name

logger = logging.getLogger(__name__)

NEUTRAL = (
    "QPushButton { background-color: #ffffff; color: #334155; "
    "border: 1px solid #cbd5e1; padding: 0 12px; border-radius: 5px; } "
    "QPushButton:hover { background-color: #f1f5f9; border-color: #94a3b8; } "
    "QPushButton:disabled { color: #cbd5e1; border-color: #e5e7eb; }")
GREEN = (
    "QPushButton { background-color: #16a34a; color: white; font-weight: 600; "
    "padding: 0 14px; border-radius: 5px; } QPushButton:hover { background-color: #15803d; } "
    "QPushButton:disabled { background-color: #bbf7d0; }")
LEVELS = {"good": ("●", "#15803d"), "bad": ("■", "#b91c1c"), "wait": ("●", "#1d4ed8"),
          "off": ("●", "#64748b"), "found": ("○", "#1d4ed8")}
NOT_INSTALLED = ("Telemetry is not installed yet.\n\nIt reads the counters of your switches and of "
                 "netgen into one database, which you query with your own client.\n"
                 "One netgen server is enough: press Install Telemetry…\n\nYou have a Prometheus "
                 "or another telemetry server already? Press Add Telemetry Server…")
# What has Start and Stop
RUNS = ("collector", "switch", "server", "destination")


def button(name: str, what, tip: str = "", look: str = NEUTRAL) -> QPushButton:
    made = QPushButton(name)
    made.setCursor(Qt.PointingHandCursor)
    made.setFixedHeight(24)
    made.setStyleSheet(look)
    made.setToolTip(tip)
    made.setAutoDefault(False)
    made.clicked.connect(lambda _checked=False: what())
    return made


def _some(names: List[str]) -> str:
    return ", ".join(names) if len(names) < 4 else f"{len(names)} rows"


class TelemetryTab(QWidget):
    POLL_MS = 3000
    EVERYTHING = 30     # seconds: how often all servers are asked, not only the collector
    COLUMNS = ("Status", "Name", "Address", "Connected to", "Data", "Every", "Last value")

    def __init__(self, parent_window):
        super().__init__(parent_window)
        self.main_window = parent_window
        self._looks: Dict[str, Dict[str, Any]] = {}     # {server: what it said last}
        self._rows: List[tc.Row] = []
        self._asking = self._busy = False
        self._again = False             # somebody wants the newest state after this look
        self._all_at = 0.0              # when all servers were asked last
        self._said_until = 0.0
        self._login: Optional[Dict[str, Any]] = None
        self._chosen_collector = ""
        self._install_next = False
        self._choose_next: List[str] = []       # rows to select when they come
        self._removed: List[tc.Row] = []        # what the user took out of the list
        self._own: Optional[tc.Row] = None      # the telemetry server, also when it is out of the list

        outer = QVBoxLayout(self)
        outer.setContentsMargins(2, 2, 2, 2)
        outer.setSpacing(0)
        bar_frame = QFrame()
        bar_frame.setStyleSheet("QFrame { background-color: #f3f4f6; border: 1px solid #e5e7eb; "
                                "border-bottom: none; } QLabel { border: none; }")
        bar = QHBoxLayout(bar_frame)
        bar.setContentsMargins(6, 0, 6, 0)
        bar.setSpacing(6)
        self.add_button = button("Add Switch…", self.add, "", GREEN)
        self.install_button = button(
            "Install Telemetry…", self.install, "Telegraf and Prometheus on one of your netgen "
            "servers, for all of them.", GREEN)
        self.edit_button = button("Edit…", self.edit, "Address, login and data. Of a device that "
                                  "was found: its name and address.")
        self.start_button = button("Start", self.start, "What is added runs only after this.")
        self.stop_button = button("Stop", self.stop, "It stays in the list, with what is stored "
                                  "of it. Stop the telemetry server, and all of it stops.")
        self.remove_button = button("Remove", self.remove_or_bring_back)
        self.values_button = button("Values…", self.show_values,
                                    "Everything that this switch sent last.")
        self.check_button = button("Check…", self.show_check, "Is the telemetry of this switch "
                                   "right? What netgen sent, received and lost, against what the "
                                   "switch reported.")
        self.report_button = button("Test Report…", self.show_report, "Where the packets of a "
                                    "test were lost: sent, into and out of each switch, received.")
        for one in (self.install_button, self.add_button, self.start_button, self.stop_button,
                    self.edit_button, self.remove_button, self.values_button, self.check_button,
                    self.report_button):
            bar.addWidget(one)
        self.status = StatusLine()
        self.status.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        bar.addStretch(1)
        bar.addWidget(self.status)
        self.collector_box = QComboBox()
        self.collector_box.setFixedHeight(24)
        self.collector_box.setToolTip("Telemetry is installed on several servers. This one is shown.")
        self.collector_box.activated.connect(self._choose_collector)
        bar.addWidget(self.collector_box)
        self.count = QLabel()
        bar.addWidget(self.count)
        add_line(outer, bar_frame)

        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setWordWrap(False)
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.ExtendedSelection)
        self.table.verticalHeader().hide()
        set_table_look(self.table)
        header = self.table.horizontalHeader()
        header.setSortIndicator(-1, Qt.AscendingOrder)
        for column, width in enumerate((140, 160, 130, 180, 230, 60, 90)):
            self.table.setColumnWidth(column, max(width, self.table.columnWidth(column)))
        header.setSectionResizeMode(4, QHeaderView.Stretch)
        self.table.setSortingEnabled(True)
        self.table.itemSelectionChanged.connect(self._show_buttons)
        self.table.itemDoubleClicked.connect(self._double_click)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._menu)
        outer.addWidget(self.table, 1)
        self._empty = FilterOverlay(self.table, "")

        self.why = QLabel()
        self.why.setTextFormat(Qt.PlainText)
        self.why.setWordWrap(True)
        self.why.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.why.setContentsMargins(8, 6, 8, 6)
        self.removed_button = button("", self._toggle_removed, "What was taken out of the list. "
                                     "There it can be brought back.")
        self.removed_button.setCheckable(True)
        below = QHBoxLayout()
        below.setContentsMargins(0, 3, 6, 3)
        below.addWidget(self.why, 1)
        below.addStretch(0)
        below.addWidget(self.removed_button)
        outer.addLayout(below)
        outer.addWidget(self._query_box())

        self._timer = QTimer(self)
        self._timer.setInterval(self.POLL_MS)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        self._show()

    def _query_box(self) -> QFrame:
        """What leaves this server: to a client that asks, or to a telemetry
        server that gets everything"""
        self.query_box = frame = QFrame()
        frame.setObjectName("query")
        frame.setStyleSheet("#query { background: #f8fafc; border: 1px solid #cbd5e1; "
                            "border-radius: 6px; }")
        page = QVBoxLayout(frame)
        page.setContentsMargins(12, 7, 8, 7)
        line, self.login_line = QHBoxLayout(), QWidget()
        page.addLayout(line)
        page.addWidget(self.login_line)
        below = QHBoxLayout(self.login_line)
        below.setContentsMargins(0, 0, 0, 0)
        self.query_title = QLabel()
        self.query_title.setToolTip("With Grafana, or any other client that can query Prometheus.")
        self.address = QLabel()
        self.login_text = QLabel()
        for one in (self.address, self.login_text):
            one.setTextFormat(Qt.PlainText)
            one.setTextInteractionFlags(Qt.TextSelectableByMouse)
            one.setStyleSheet("font-family: Menlo, Consolas, 'DejaVu Sans Mono', monospace; "
                              "font-size: 12px;")
        self.copy_button = button("Copy Address", self._copy_address)
        self.login_button = button("Show Login", self._toggle_login, "The user name and the "
                                   "password that the database asks for.")
        self.password_button = button("Copy Password", self._copy_password)
        self.connect_button = button(
            "Connect a Client…", self.show_connect, "The steps and ready-made settings for "
            "Grafana, your own Prometheus or Telegraf, or a script.")
        self.server_button = button(
            "Add Telemetry Server…", self.add_server, "You have a Prometheus or another telemetry "
            "server somewhere else: it gets everything that is stored here.")
        for one in (self.query_title, self.address, self.copy_button, self.login_button,
                    self.connect_button):
            line.addWidget(one)
        line.addStretch(1)
        line.addWidget(self.server_button)
        below.addWidget(self.login_text)
        below.addWidget(self.password_button)
        below.addStretch(1)
        return frame

    # ------------------------------------------------------------ the servers

    def _servers(self) -> List[Dict[str, Any]]:
        return [s for s in getattr(self.main_window, "server_interfaces", None) or ()
                if s.get("address")]

    def names(self) -> Dict[str, str]:
        return {s["address"].rstrip("/"): f"TG {s.get('tg_id', '0')}" for s in self._servers()}

    def _online(self) -> List[str]:
        return [s["address"].rstrip("/") for s in self._servers() if s.get("online", True)]

    def looks(self) -> Dict[str, Dict[str, Any]]:
        """What the servers said that are in the list now. One that is offline
        is not asked: what it said is old."""
        online = set(self._online())
        return {s: self._looks[s] if s in online else
                {**self._looks[s], "error": "the server is offline", "code": 0}
                for s in self.names() if s in self._looks}

    def collector(self) -> str:
        """The server where telemetry is installed. Of several the chosen one."""
        have = tc.collectors(self.looks())
        if self._chosen_collector in have:
            return self._chosen_collector
        return have[0] if have else ""

    def stopped(self) -> bool:
        look = self.looks().get(self.collector()) or {}
        return (look.get("status") or {}).get("state") == "stopped"

    def title_of(self, server: str) -> str:
        return server_name(self.main_window, server)

    def _choose_collector(self, _index: int) -> None:
        self._chosen_collector = self.collector_box.currentData() or ""
        self._hide_login()
        self._show()

    # ----------------------------------------------------------- to look again

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.refresh()

    def _tick(self) -> None:
        if self.isVisible() and QApplication.activeModalWidget() is None:
            self.refresh(everything=time.monotonic() - self._all_at > self.EVERYTHING)

    def refresh(self, everything: bool = True) -> None:
        """Ask the servers, in the background."""
        if self._asking:
            self._again = self._again or everything
            return
        online = self._online()
        collector = self.collector()
        wanted = online if everything or not collector or set(online) - set(self._looks) \
            else [s for s in (collector,) if s in online]
        if not wanted:
            self._show()
            return
        self._asking = True
        if len(wanted) == len(online):
            self._all_at = time.monotonic()
        in_background(self, lambda: side_by_side(tc.look, wanted),
                      lambda answers, error: self._looked(wanted, answers or [], error))

    def _looked(self, servers, answers, error) -> None:
        self._asking = False
        if error is not None:
            logger.warning(f"[TELEMETRY] {error}")
        for server, said in zip(servers, answers):
            before = self._looks.get(server)
            if said["error"] and before and before["status"]:
                # It may only be busy: its rows stay, with a word about it.
                said = {**before, "error": said["error"], "code": said["code"]}
            self._looks[server] = said
        self._show()
        if self._again:
            self._again = False
            self.refresh()
        elif self._install_next:
            self._install_next = False
            self.install()

    # ----------------------------------------------------------------- to show

    def _say(self, text: str, bad: bool = False) -> None:
        self._said_until = time.monotonic() + 10
        self.status.setStyleSheet(f"color: {'#b91c1c' if bad else '#475569'}; font-size: 11px;")
        self.status.setText(text)

    def _nothing(self) -> str:
        """What to read in an empty table"""
        looks, names = self.looks(), self.names()
        if not names:
            return "There is no server yet. Add one: Server → Add TGEN Chassis…"
        if not self._online():
            return "No server is online."
        if not looks:
            return "Asking the servers…"
        if self._removed:
            return ("Everything is taken out of the list. Press Show Removed to bring something "
                    "back, or Add Switch… to add one.")
        if any(look["status"] for look in looks.values()):
            return NOT_INSTALLED
        older = [names[s] for s, look in looks.items() if look["older"]]
        if older:
            return (f"{' and '.join([', '.join(older[:-1]), older[-1]] if older[1:] else older)} "
                    f"run{'' if older[1:] else 's'} an older netgen without telemetry.\n"
                    "Upgrade a server: Install → Install / Upgrade Server…")
        server, look = next(iter(looks.items()))
        return f"{names[server]}: " + (login_problem(look["code"], look["error"])
                                       if look["code"] in (401, 403) else tc.sentence(look["error"]))

    def _show(self) -> None:
        looks, collector = self.looks(), self.collector()
        have = tc.collectors(looks)
        can = [s for s, look in looks.items() if look["status"]]
        self.install_button.setVisible(bool(can) and not have)
        self.add_button.setVisible(bool(have))
        self.collector_box.setVisible(len(have) > 1)
        titles = [(self.title_of(s), s) for s in have]
        if [(self.collector_box.itemText(n), self.collector_box.itemData(n))
                for n in range(self.collector_box.count())] != titles:
            self.collector_box.clear()
            for title, server in titles:
                self.collector_box.addItem(title, server)
        self.collector_box.setCurrentIndex(max(0, self.collector_box.findData(collector)))

        rows = tc.rows_of(collector, looks, self.names())
        if not have:        # nobody can read them yet
            rows = [r._replace(data="A switch beside your servers") for r in rows if r.kind == "found"]
        self._removed = [r for r in rows if r.hidden]
        self._own = next((r for r in rows if r.kind == "collector"), None)
        self.removed_button.setVisible(bool(self._removed))
        self.removed_button.setText("Hide Removed" if self.removed_button.isChecked() else
                                    f"Show Removed ({len(self._removed)})")
        if not self.removed_button.isChecked():
            rows = [r for r in rows if not r.hidden]
        self._show_rows([r._replace(label="Removed", data="Telemetry server. Select it and press "
                                    "Bring Back.", text="") if r.hidden and r is self._own else r
                         for r in rows])
        self._empty.set_message(self._nothing())
        self._show_count(rows, looks.get(collector))
        self._show_why()
        status = (looks.get(collector) or {}).get("status") or {}
        self.query_box.setVisible(bool(can))
        to_query = self._own is not None and not self._own.hidden
        self.query_title.setText(
            "<b>Your own telemetry server</b>" if not to_query else "<b>Query this server</b>"
            + (" (stopped)" if self.stopped() else ""))
        for one in (self.address, self.copy_button, self.login_button, self.connect_button):
            one.setVisible(to_query)
        if collector:
            self.address.setText(tc.query_address(collector, status))
        self._show_login()
        self._show_buttons()
        if time.monotonic() > self._said_until:
            self.status.setText("")

    def _show_rows(self, rows: List[tc.Row]) -> None:
        chosen = set(self.chosen_keys())
        if set(self._choose_next) & {r.key for r in rows}:
            chosen, self._choose_next = set(self._choose_next), []
        self._rows = rows
        quiet = self.table.blockSignals(True)
        sort = capture_sort_state(self.table)
        self.table.setSortingEnabled(False)
        if self.table.rowCount() != len(rows):
            self.table.setRowCount(len(rows))
        for number, row in enumerate(rows):
            mark, color = LEVELS[row.level]
            for column, text in enumerate((f"{mark} {row.label}", row.name, row.address, row.beside,
                                           row.data, row.every, row.last)):
                item = self.table.item(number, column)
                if item is None:
                    item = QTableWidgetItem()
                    self.table.setItem(number, column, item)
                if item.text() != text:
                    item.setText(text)
                item.setToolTip(row.text or (f"{text}, port {row.about.get('port')}"
                                             if column == 2 and row.kind == "switch" else text))
                item.setData(Qt.ForegroundRole, QColor(color) if not column else
                             QColor("#64748b") if row.level == "found" and column == 4 else
                             QColor("#111827") if row.level == "bad" else None)
                item.setData(Qt.BackgroundRole, QColor("#fef3f2") if row.level == "bad" else None)
                if not column:
                    item.setData(Qt.UserRole, row.key)
        self.table.setSortingEnabled(True)
        restore_sort_state(self.table, sort)
        if set(self.chosen_keys()) != chosen:
            self.table.clearSelection()
            model = self.table.selectionModel()
            for number in range(self.table.rowCount()):
                if self._key_at(number) in chosen:
                    model.select(self.table.model().index(number, 0), model.Select | model.Rows)
        self.table.blockSignals(quiet)
        self._empty.refresh()

    def _show_count(self, rows, look) -> None:
        text, level = tc.summary(rows)
        back, front = {"good": ("#dcfce7", "#166534"), "bad": ("#fee2e2", "#991b1b"),
                       "off": ("#f1f5f9", "#475569")}[level]
        if look is None:
            text = text if rows else "not installed"
            back, front = "#f1f5f9", "#475569"
        elif look["error"]:
            text, back, front = "no answer", "#e2e8f0", "#475569"
        self.count.setText(f"● {text}")
        self.count.setToolTip("The table shows what was known before." if look and look["error"] else "")
        self.count.setStyleSheet(f"background: {back}; color: {front}; font-size: 11px; "
                                 "padding: 2px 10px; border-radius: 9px;")

    def _show_why(self) -> None:
        looks, collector = self.looks(), self.collector()
        look = looks.get(collector) or {}
        text, bad = "", True
        if look.get("error"):
            text = f"{self.title_of(collector)}: {tc.sentence(look['error'])}"
        elif not collector and self._rows:
            text, bad = ("Telemetry is not installed yet. Press Install Telemetry…: one netgen "
                         "server is enough."), False
        else:
            text, bad = tc.why_line(self._rows, self.chosen_keys())
            newer = tc.newer_programs(look.get("status"))
            if newer and not text:
                text = (f"{self.title_of(collector)} can get {newer}: Install → Install "
                        "Telemetry…. Your switches and the stored values stay.")
        self.why.setText(text)
        self.why.setVisible(bool(text))
        self.why.setStyleSheet(f"color: {'#b91c1c' if bad else '#475569'};")

    # ------------------------------------------------------------- what is chosen

    def _key_at(self, number: int) -> str:
        item = self.table.item(number, 0)
        return str(item.data(Qt.UserRole) or "") if item is not None else ""

    def chosen_keys(self) -> List[str]:
        return [key for key in (self._key_at(i.row()) for i in
                                self.table.selectionModel().selectedRows()) if key]

    def chosen(self, *kinds: str) -> List[tc.Row]:
        keys = self.chosen_keys()
        return [r for r in self._rows if r.key in keys and r.kind in kinds]

    def _show_buttons(self) -> None:
        mine, servers = self.chosen("switch", "destination"), self.chosen("server")
        runs = self.chosen(*RUNS)
        switches = [r for r in mine if r.kind == "switch"]
        free = not self._busy
        found = self.chosen("found", "found_server")
        gone = [r for r in self.chosen("found", "found_server", "collector") if r.hidden]
        listed = [r for r in found + self.chosen("collector") if not r.hidden]
        keeps = self._keeps()
        self.add_button.setText("Add" if found and all(r.kind == "found_server" for r in found)
                                else "Add Switch…")
        self.add_button.setEnabled(free and not (found and all(r.hidden for r in found)))
        self.server_button.setEnabled(free)
        self.edit_button.setEnabled(free and len(self.chosen_keys()) == 1 and (
            len(mine) == 1 or keeps and any(r.kind == "found" for r in listed)))
        self.start_button.setEnabled(free and any(self._can_start(r) and not r.hidden for r in runs))
        self.stop_button.setEnabled(free and any(r.started for r in runs))
        back = bool(gone) and not mine + servers + listed
        self.remove_button.setText("Bring Back" if back else "Remove")
        self.remove_button.setEnabled(free and bool(mine + servers or keeps and listed + gone))
        self.remove_button.setToolTip(
            "It is in the list again." if back else
            "This netgen server is too old to remember it. Upgrade it: Install → Install / "
            "Upgrade Server…" if listed and not keeps else
            "Out of the list. What was added is not read any more, or gets nothing more. What is "
            "stored stays until it is too old.")
        for one in (self.values_button, self.check_button):
            one.setEnabled(len(switches) == 1 and len(mine) == 1)
        self._show_why()

    @staticmethod
    def _can_start(row: tc.Row) -> bool:
        """A telemetry server that broke down can be started again."""
        return not row.started or row.kind == "collector" and row.level == "bad"

    def _keeps(self) -> bool:
        """The server can remember what was taken out of the list or corrected."""
        look = self.looks().get(self.collector()) or {}
        return "found" in (look.get("status") or {})

    def _toggle_removed(self) -> None:
        self._show()

    def _double_click(self, _item) -> None:
        if self.chosen("found", "found_server"):
            if self.add_button.isEnabled():
                self.add()
        elif self.chosen("switch", "destination"):
            self.edit()

    def _menu(self, place) -> None:
        if self.table.itemAt(place) is None:
            return
        menu = QMenu(self.table)
        for one in (self.add_button, self.start_button, self.stop_button, self.edit_button,
                    self.values_button, self.check_button, self.remove_button):
            if one.isEnabled() and not one.isHidden() and (
                    one is not self.add_button or self.chosen("found", "found_server")):
                menu.addAction(one.text(), one.click)
        if menu.actions():
            menu.exec_(self.table.viewport().mapToGlobal(place))
        menu.deleteLater()

    # ------------------------------------------------------------ what it does

    def _do(self, work, done: str, more=lambda: "") -> None:
        """work() returns a sentence why it failed, or "". In the background.
        more() is asked when it is done: what there is to say besides."""
        self._busy = True
        self._show_buttons()

        def answered(why, error):
            self._busy = False
            why = why or (tc.sentence(str(error)) if error else "")
            self._say(why or " ".join(filter(None, (done, more()))), bool(why))
            self._show_buttons()
            self.refresh()
        in_background(self, work, answered)

    def install(self, server: str = "") -> None:
        """Also again, to repair it or for newer programs."""
        from widgets.telemetry_install_dialog import TelemetryInstallDialog
        from widgets.tool_install_dialog import open_install
        looks, online = self.looks(), self._online()
        if online and not set(online) & set(looks):     # the menu came before the first look
            self._install_next = True
            self.refresh()
            return
        can = [s for s, look in looks.items() if look["status"]]
        if not can:
            QMessageBox.information(self, "Install Telemetry", self._nothing())
            return
        first = server or self.collector() or chosen_server(self.main_window)
        open_install(self.main_window, TelemetryInstallDialog, can, {s: self.title_of(s) for s in can},
                     first if first in can else can[0], self._install_closed)

    def _install_closed(self, window, _agreed: bool) -> None:
        done = [page.server for page in window.pages if page.installed]
        self.installed_behind(done[0] if done else window.server, bool(done))

    def installed_behind(self, server: str, good: bool) -> None:
        if good:
            self._chosen_collector = server
            self._choose_next = ["collector"]
        self.refresh()

    def add(self) -> None:
        collector = self.collector()
        if not collector:
            self.install()
            return
        found = [r for r in self.chosen("found", "found_server") if not r.hidden]
        servers = [r.about["server"] for r in found if r.kind == "found_server"]
        switches = [r for r in found if r.kind == "found"]
        if servers:
            self._do(lambda: tc.read_servers(collector, servers),
                     ", ".join(self.title_of(s) for s in servers) + ": added. Press Start.")
        before, added = None, []
        for row in switches or ([None] if not servers else []):
            before = self._switch_window(collector, row.about if row else None, before, added)
            if not before:
                break

    def _switch_window(self, collector: str, about, before=None, added=None):
        """The settings that were saved, or None. `added`: the rows of those
        that were added together, to be selected for Start."""
        from widgets.telemetry_switch_dialog import SwitchDialog
        window = SwitchDialog(self.main_window, collector, self.title_of(collector), about)
        if before:
            window.begin_like(before)
        good = window.settings() if window.exec_() and window.saved else None
        if good:
            self._saved("switch", window.saved, [] if added is None else added)
        window.deleteLater()
        return good

    def add_server(self) -> None:
        """A telemetry server that the user has somewhere else"""
        collector = self.collector()
        if not collector:
            self._server_without_telemetry()
        elif "destinations" not in (self.looks()[collector]["status"] or {}):
            QMessageBox.information(
                self, "Add Telemetry Server", f"{self.title_of(collector)} runs an older netgen "
                "that can't send to other telemetry servers. Upgrade it: Install → Install / "
                "Upgrade Server…")
        else:
            self._server_window(collector)

    def _server_window(self, collector: str, about=None) -> None:
        from widgets.telemetry_server_dialog import TelemetryServerDialog
        window = TelemetryServerDialog(self.main_window, collector, self.title_of(collector), about)
        if window.exec_() and window.saved:
            self._saved("destination", window.saved, [])
        window.deleteLater()

    def _saved(self, kind: str, one: Dict[str, Any], added: List[str]) -> None:
        added.append(f"{kind} {one.get('id')}")
        self._choose_next = list(added)
        self._say(f"{one.get('name')} is saved." + ("" if one.get("started") else " Press Start."))
        self.refresh()

    def _server_without_telemetry(self) -> None:
        box = QMessageBox(QMessageBox.Question, "Add Telemetry Server",
                          "Telemetry is not installed on a netgen server yet.", parent=self)
        box.setInformativeText(
            "Install it to read your switches, to get test reports, and to send all of it to your "
            "telemetry server.\n\nOr let your own Prometheus or Telegraf read the netgen servers "
            "without it: streams, loss, ports and devices.")
        install = box.addButton("Install Telemetry…", QMessageBox.AcceptRole)
        read = box.addButton("Let Mine Read netgen…", QMessageBox.ActionRole)
        box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(install)
        box.exec_()
        if box.clickedButton() is install:
            self.install()
        elif box.clickedButton() is read:
            self._connect_directly()
        box.deleteLater()

    def _edit_found(self, row: tc.Row) -> None:
        from widgets.telemetry_found_dialog import FoundDialog
        window = FoundDialog(self.main_window, row.about, row.beside)
        if window.exec_():
            changes = window.changes()
            self._keep([{"key": row.about["key"], **changes}],
                       f"{changes['name'] or row.about['as_found']['name']} is saved.")
        window.deleteLater()

    def _keep(self, found: List[Dict[str, Any]], done: str) -> None:
        collector = self.collector()

        def work():
            why = tc.ask(collector, "/api/telemetry/found", {"found": found}, "PUT").error
            return tc.sentence(why) if why else ""
        self._do(work, done)

    def edit(self) -> None:
        found = self.chosen("found")
        if len(found) == 1 and len(self.chosen_keys()) == 1:
            self._edit_found(found[0])
            return
        chosen = self.chosen("switch", "destination")
        if len(chosen) == 1:
            one = chosen[0]
            (self._switch_window if one.kind == "switch" else self._server_window)(
                self.collector(), one.about)

    @staticmethod
    def _path_of(row: tc.Row) -> str:
        return ("/api/telemetry/switches/" if row.kind == "switch" else
                "/api/telemetry/destinations/") + str(row.about["id"])

    def start(self) -> None:
        rows = [r for r in self.chosen(*RUNS) if self._can_start(r) and not r.hidden]
        own = self._own
        if rows and own is not None and not own.started and own not in rows:
            box = QMessageBox(QMessageBox.Question, "Start",
                              f"The telemetry server on {own.name} is stopped.", parent=self)
            box.setInformativeText("Nothing is read or sent without it. Start it too?")
            both = box.addButton("Start Both", QMessageBox.AcceptRole)
            box.addButton(QMessageBox.Cancel)
            box.setDefaultButton(both)
            box.exec_()
            yes = box.clickedButton() is both
            box.deleteLater()
            if not yes:
                return
            rows = [own, *rows]
        self._run(rows, True)

    def stop(self) -> None:
        self._run([r for r in self.chosen(*RUNS) if r.started], False)

    def _run(self, rows: List[tc.Row], start: bool) -> None:
        collector = self.collector()
        own = [r for r in rows if r.kind == "collector"]
        servers = {str(r.about["address"]).rstrip("/"): start for r in rows if r.kind == "server"}
        port = ((self.looks().get(collector) or {}).get("status") or {}).get("port")
        moved: List[str] = []

        def work():
            for row in rows:
                if row.kind in ("switch", "destination"):
                    said = tc.ask(collector, self._path_of(row), {"started": start}, "PUT", 30)
                    if said.error:
                        return f"{row.name}: {tc.sentence(said.error)}"
            why = tc.read_servers(collector, started=servers) if servers else ""
            if own and not why:     # last: then it starts with all of them at once
                said = tc.ask(collector, "/api/telemetry/run",
                              {"do": "start" if start else "stop"}, seconds=180)
                why = f"{own[0].name}: {tc.sentence(said.error)}" if said.error else ""
                now = (said.data or {}).get("port") or port
                if not why and now != port:
                    moved.append(f"Another program has port {port}: queries go to port {now} now.")
            return why
        if rows:
            names = ", ".join(r.name for r in rows)
            self._say(f"{'Starts' if start else 'Stops'} {names}…")
            self._do(work, f"{names}: {'started' if start else 'stopped'}.", lambda: " ".join(moved))

    def remove_or_bring_back(self) -> None:
        chosen = [r for r in self._rows if r.key in self.chosen_keys()]
        if chosen and all(r.hidden for r in chosen):
            names = [r.name for r in chosen]
            self._keep([{"key": r.about["key"], "hidden": False} for r in chosen],
                       f"{_some(names)}: in the list again.")
        else:
            self.remove()

    def remove(self) -> None:
        """What was added is deleted. What netgen finds by itself would come
        again: the server remembers that it is not wanted."""
        collector = self.collector()
        switches, servers = self.chosen("switch"), self.chosen("server")
        gets = self.chosen("destination")
        own = [r for r in self.chosen("collector") if not r.hidden and self._keeps()]
        out = [r for r in self.chosen("found", "found_server") if not r.hidden and self._keeps()]
        if not switches + servers + gets + own + out:
            return
        names = _some([r.name for r in own + switches + servers + gets + out])
        asks = []
        if own and own[0].started:
            asks.append(f"Stop the telemetry server on {own[0].name}, and take it out of the list?"
                        "\n\nNothing is read, stored or sent any more. The programs and what is "
                        "stored stay on the server.")
        if switches + servers:
            asks.append(f"Read {', '.join(r.name for r in switches + servers)} no longer?\n\n"
                        "What is stored stays in the database until it is too old.")
        if gets:
            asks.append(f"Send nothing more to {', '.join(r.name for r in gets)}?\n\n"
                        "What it has already stays there.")
        if [r for r in switches + gets if r.about.get("has_password") or r.about.get("has_secret")]:
            asks.append("The stored login is deleted from the netgen server.")
        if asks and QMessageBox.question(
                self, "Remove", "\n\n".join(asks),
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        # An added one would be found again at once: its cable is still there.
        hide = [{"key": key, "hidden": True} for key in dict.fromkeys(
            [k for r in switches + servers if self._keeps() for k in r.about.get("keys") or ()]
            + [r.about["key"] for r in out + own])]

        def work():
            for row in switches + gets:
                said = tc.ask(collector, self._path_of(row), method="DELETE", seconds=30)
                if said.error and said.code != 404:
                    return f"{row.name}: {tc.sentence(said.error)}"
            why = tc.read_servers(collector, (), [r.about["address"] for r in servers]) \
                if servers else ""
            if own and own[0].started and not why:
                why = tc.ask(collector, "/api/telemetry/run", {"do": "stop"}, seconds=180).error
            if hide and not why:
                why = tc.ask(collector, "/api/telemetry/found", {"found": hide}, "PUT").error
            return tc.sentence(why) if why else ""
        self._do(work, f"{names}: removed.",
                 lambda: "Show Removed has what netgen found." if hide else "")

    def show_values(self) -> None:
        from widgets.telemetry_values_window import ValuesWindow
        chosen = self.chosen("switch")
        if len(chosen) == 1 and not self._is_open(ValuesWindow, chosen[0].about["id"]):
            self._open(ValuesWindow(self.main_window, self.collector(), chosen[0].about["id"],
                                    chosen[0].name, chosen[0].text), chosen[0].about["id"])

    def show_check(self) -> None:
        from widgets.telemetry_check_window import CheckWindow
        chosen = self.chosen("switch")
        if len(chosen) == 1 and not self._is_open(CheckWindow, chosen[0].about["id"]):
            self._open(CheckWindow(self.main_window, self, chosen[0].about), chosen[0].about["id"])

    def _open(self, window, switch_id: str) -> None:
        window.about_switch = (self.collector(), switch_id)
        window.show()

    def _is_open(self, kind, switch_id: str) -> bool:
        """One window of a kind for each switch: that one comes to the front."""
        for window in QApplication.topLevelWidgets():
            if isinstance(window, kind) and window.isVisible() and (
                    getattr(window, "about_switch", None) == (self.collector(), switch_id)):
                window.setWindowState(window.windowState() & ~Qt.WindowMinimized)
                window.raise_()
                window.activateWindow()
                return True
        return False

    def show_report(self, stream: str = "") -> None:
        from widgets.telemetry_report_window import ReportWindow
        ReportWindow(self.main_window, self, stream).show()

    # ---------------------------------------------------------------- to query

    def _copy_address(self) -> None:
        QApplication.clipboard().setText(self.address.text())
        self._say("The address is copied.")

    def _copy_password(self) -> None:
        if self._login:
            QApplication.clipboard().setText(self._login["password"])
            self._say("The password is copied.")

    def _hide_login(self) -> None:
        self._login = None
        self._show_login()

    def _show_login(self) -> None:
        self.login_button.setText("Hide Login" if self._login else "Show Login")
        self.login_line.setVisible(bool(self._login))
        self.login_text.setText(f"User {self._login['user']}, password {self._login['password']}"
                                if self._login else "")

    def _toggle_login(self) -> None:
        if self._login:
            self._hide_login()
            return
        self.fetch_login(lambda login: (setattr(self, "_login", login), self._show_login()))

    def fetch_login(self, then) -> None:
        """then(the login) when the server gave it; else the reason is shown"""
        collector = self.collector()

        def answered(answer, error):
            why = str(error) if error else answer.error
            if why:
                self._say(login_problem(answer.code, why) if answer and answer.code in (401, 403)
                          else tc.sentence(why), True)
            elif collector == self.collector():
                then(answer.data)
        in_background(self, lambda: tc.ask(collector, "/api/telemetry/login"), answered)

    def show_connect(self) -> None:
        from widgets.telemetry_connect_dialog import ConnectDialog
        address = self.address.text()
        self.fetch_login(lambda login: ConnectDialog(
            self.main_window, address, login, stopped=self.stopped()).show())

    def _connect_directly(self) -> None:
        """No telemetry is installed: the user's client reads each server."""
        from utils.telemetry_connect import Source
        from widgets.telemetry_connect_dialog import ConnectDialog
        can = {s: self.title_of(s) for s, look in self.looks().items()
               if look["status"] and s in self._online()}

        def answered(said, error):
            sources, why = said or ([], tc.sentence(str(error)))
            if why:
                self._say(why, True)
            else:
                ConnectDialog(self.main_window, sources=[Source(*s) for s in sources]).show()
        in_background(self, lambda: tc.read_directly(can), answered)

    # ----------------------------------------------------------------- the end

    def cleanup_threads(self) -> None:
        self._timer.stop()
