"""The captures of all servers: start them on several ports, see how far they
are, stop, save, replay and delete them. Capture → All Captures…"""
import os
import time

from PyQt5 import sip
from PyQt5.QtCore import QDateTime, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QBrush, QColor
from PyQt5.QtWidgets import (
    QAbstractItemView, QDialog, QFileDialog, QGroupBox, QHBoxLayout, QHeaderView, QLineEdit,
    QMessageBox, QPushButton, QSpinBox, QTableWidget, QTableWidgetItem, QVBoxLayout)

from capture_client import PacketCaptureClient
from utils.devices_tab_background import in_background, side_by_side
from utils.stream_ports import split_port
from widgets.add_device_dialog import AddDeviceDialog
from widgets.empty_state_overlay import EmptyStateOverlay
from widgets.l2_emulation_tab import StatusLine, server_name
from widgets.port_picker import PortField, known_ports

COLUMNS = ("Server", "Port", "State", "Packets", "Lost", "Size", "Started", "Lasted", "Filter")
LOST = ("The server could not write them as fast as they came. A filter, or keeping only the "
        "beginning of each packet, helps.")
OLDER = "runs an older netgen. Upgrade it to see and start its captures here"
DOWNLOADS = os.path.expanduser("~/Downloads")


def size_text(size):
    for unit in ("bytes", "KB", "MB"):
        if size < 1000:
            break
        size /= 1000
    else:
        unit = "GB"
    return f"{size:,.0f} {unit}" if unit == "bytes" or size >= 100 else f"{size:.1f} {unit}"


def when_text(seconds):
    """The time on this computer, with the date when it was not today"""
    then = QDateTime.fromSecsSinceEpoch(int(seconds))
    return then.toString("HH:mm:ss" if then.date() == QDateTime.currentDateTime().date()
                         else "yyyy-MM-dd HH:mm")


def time_text(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if hours else f"{minutes} min {seconds} s" if minutes else f"{seconds} s"


def state_text(row):
    if row["running"]:
        limits = row.get("limits") or {}
        until = [f"{limits[key]:,} {key}" for key in ("packets", "seconds") if key in limits]
        return "Capturing" + (f", at most {' or '.join(until)}" if until else "")
    why = row.get("ended") or "stopped"
    return why[:1].upper() + why[1:]


def free_name(folder, name):
    """A name that no file in the folder has"""
    base, end = os.path.splitext(name)
    number, path = 1, os.path.join(folder, name)
    while os.path.exists(path):
        number += 1
        path = os.path.join(folder, f"{base} ({number}){end}")
    return path


class CapturesWindow(QDialog):
    doing = pyqtSignal(str)     # from the thread that fetches a file
    _put = staticmethod(AddDeviceDialog._put)

    def __init__(self, window, ports=()):
        """``window``: the main window. ``ports``: "TG 0 - ens1f0" of each port
        to begin with, else those that are selected in the server tree."""
        super().__init__(window)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle("Captures")
        self._window, self._rows, self._answers = window, [], {}
        self._asking = self._busy = False
        self._said = 0      # until when the line below tells what was done
        known = known_ports(window)

        group = QGroupBox("New capture")
        grid = AddDeviceDialog._grid(group, margins=(10, 8, 10, 10))
        self.ports = PortField(", ".join(ports or known.selected), known, several=True,
                               tip="Each port gets a capture and a file of its own.",
                               none="Choose the ports to capture.", for_device=False)
        self._put(grid, 0, 0, "Ports", self.ports)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("All packets, or e.g. udp port 4791")
        self._put(grid, 0, 1, "Filter", self.filter,
                  "Which packets to keep, in the words of tcpdump: arp, icmp, host 192.0.2.1, "
                  "net 10.0.0.0/8, tcp port 179, vlan 100. With and, or, not. "
                  "Packets in a VLAN are found as well.")
        self.packets = self._limit(10 ** 9, " packets", "No limit")
        self._put(grid, 1, 0, "Stop after", self.packets, "It ends by itself after so many packets.")
        self.seconds = self._limit(7 * 86400, " seconds", "No limit")
        self._put(grid, 1, 1, "Or after", self.seconds,
                  "It ends by itself after this time. Each capture ends at 2 GB.")
        self.beginning = self._limit(262144, " bytes", "All of it")
        self._put(grid, 2, 0, "Of each packet", self.beginning,
                  "Keep only the beginning of each packet: smaller files, and fewer lost packets "
                  "at high rates. 128 bytes have the headers.")
        self.start_button = QPushButton("Start")
        self.start_button.setDefault(True)
        self.start_button.clicked.connect(self.start)
        grid.addWidget(self.start_button, 2, 4, Qt.AlignRight)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeToContents)
        header.setSectionResizeMode(len(COLUMNS) - 1, QHeaderView.Stretch)
        self.table.itemSelectionChanged.connect(self._show_buttons)
        self._empty = EmptyStateOverlay(self.table, "Asking the servers…")

        self.status = StatusLine()
        self.doing.connect(self.status.setText)
        self.buttons = {}
        line = QHBoxLayout()
        line.addWidget(self.status, 1)
        for name, what, tip in (
                ("Stop", self.stop, "End the selected captures. Their files stay on the server."),
                ("Save…", self.save, "Copy the files of the selected captures to this computer."),
                ("Replay…", self.replay, "Save the file, and add a stream that sends it."),
                ("Delete", self.delete, "Delete the selected captures from the server.")):
            button = self.buttons[name.strip("…")] = QPushButton(name)
            button.setToolTip(tip)
            button.setAutoDefault(False)
            button.clicked.connect(what)
            line.addWidget(button)

        layout = QVBoxLayout(self)
        layout.addWidget(group)
        layout.addWidget(self.table, 1)
        layout.addLayout(line)
        screen = window.screen().availableGeometry()
        self.resize(min(1040, screen.width() - 40), min(560, screen.height() - 80))
        self._show_buttons()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.refresh)
        self._timer.start(2000)
        self.refresh()

    @staticmethod
    def _limit(most, unit, none):
        field = QSpinBox()
        field.setRange(0, most)
        field.setGroupSeparatorShown(True)
        field.setSuffix(unit)
        field.setSpecialValueText(none)
        return field

    # ------------------------------------------------------------ the list

    def _servers(self):
        """[(its address, "TG 0", whether it is online)]"""
        return [(one["address"], f"TG {one.get('tg_id', '0')}", one.get("online", True))
                for one in getattr(self._window, "server_interfaces", None) or []]

    def refresh(self):
        """Ask the servers what they capture."""
        if self._asking or not self.isVisible() and self._answers:
            return
        self._asking = True
        servers = [address for address, _, online in self._servers() if online]
        in_background(self._window, lambda: side_by_side(
            lambda address: PacketCaptureClient(address).list_captures(), servers),
            lambda answers, error: self._answered(servers, answers or []))

    def _answered(self, servers, answers):
        if sip.isdeleted(self):
            return
        self._asking = False
        self._answers = dict(zip(servers, answers))
        rows = [{**row, "server": server, "clock": time.time() - answer["now"]}
                for server, answer in self._answers.items() for row in (answer or {}).get("captures") or []]
        self._show(sorted(rows, key=lambda row: self._began(row) or 0, reverse=True))
        self._empty.set_message("No captures yet. Choose the ports above, and Start.")
        if not self._busy and time.monotonic() > self._said:
            self.status.setText(self._about_servers())

    def _say(self, text):
        self._said = time.monotonic() + 10
        self.status.setText(text)

    @staticmethod
    def _began(row):
        """In the time of this computer: the clock of the server can be wrong"""
        began = row.get("began") or row.get("until")
        return began and began + row["clock"]

    def _about_servers(self):
        said = []
        for address, name, online in self._servers():
            answer = self._answers.get(address) or {}
            said.append(f"{name} is offline" if not online else
                        f"{name} {OLDER}" if answer.get("older") else
                        f"{name} does not answer: {answer['error']}" if answer.get("error") else
                        f"{name}: {size_text(answer['free'])} free" if answer.get("free") is not None else "")
        return " · ".join(filter(None, said))

    def _show(self, rows):
        chosen = {self._key(row) for row in self.selected()}
        same = [self._key(row) for row in rows] == [self._key(row) for row in self._rows]
        self._rows = rows
        quiet = self.table.blockSignals(True)
        if not same:
            self.table.setRowCount(len(rows))
            self.table.clearSelection()
        for number, row in enumerate(rows):
            began, ends = row.get("began"), row.get("until") or time.time() - row["clock"]
            lost = row.get("dropped") or 0
            for column, (text, tip) in enumerate((
                    (server_name(self._window, row["server"]), ""), (row["port"], row["filepath"]),
                    (state_text(row), ""),
                    ("—" if row.get("packets") is None else f"{row['packets']:,}", ""),
                    ("—" if row.get("dropped") is None else f"{lost:,}", LOST if lost else ""),
                    (size_text(row["size"]), f"{row['size']:,} bytes"),
                    (when_text(self._began(row)) if self._began(row) else "—", ""),
                    (time_text(max(0, ends - began)) if began else "—", ""),
                    (row.get("filter") or "", row.get("filter") or ""))):
                item = self.table.item(number, column)
                if item is None:
                    item = QTableWidgetItem()
                    if COLUMNS[column] in ("Packets", "Lost", "Size", "Lasted"):
                        item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    self.table.setItem(number, column, item)
                if item.text() != text:
                    item.setText(text)
                item.setToolTip(tip or text)
                if COLUMNS[column] == "Lost":
                    item.setForeground(QBrush(QColor("#c2680c")) if lost else QBrush())
            if not same and self._key(row) in chosen:
                self._select(number)
        self.table.blockSignals(quiet)
        self._show_buttons()

    def _select(self, number):
        for column in range(len(COLUMNS)):
            self.table.item(number, column).setSelected(True)

    @staticmethod
    def _key(row):
        return row["server"], row["filepath"], row.get("began")

    def selected(self):
        numbers = sorted({index.row() for index in self.table.selectedIndexes()})
        return [self._rows[number] for number in numbers if number < len(self._rows)]

    def _show_buttons(self):
        rows = self.selected()
        over = [row for row in rows if not row["running"]]
        self.buttons["Stop"].setEnabled(not self._busy and len(over) < len(rows))
        self.buttons["Save"].setEnabled(not self._busy and bool(rows) and len(over) == len(rows))
        self.buttons["Replay"].setEnabled(not self._busy and len(rows) == len(over) == 1)
        self.buttons["Delete"].setEnabled(not self._busy and bool(rows) and len(over) == len(rows))
        self.start_button.setEnabled(not self._busy)

    # ------------------------------------------------------------ what it does

    def _do(self, doing, work, then):
        """work() in a thread, then ``then(answer)``, and ask the servers again."""
        self._busy = True
        self._show_buttons()
        self.status.setText(doing)

        def done(answer, error):
            if sip.isdeleted(self):
                return None
            self._busy = False
            self._show_buttons()
            self.status.setText(self._about_servers())
            self.refresh()
            return lambda: then(answer if error is None else [{"error": str(error)}])
        in_background(self._window, work, done)

    def _name_of(self, row):
        return f"{server_name(self._window, row['server'])}, {row['port']}"

    def _tell(self, title, names, answers):
        """Show what went wrong. Whether nothing did."""
        wrong = [f"{name}: {answer['error']}." for name, answer in zip(names, answers) if answer.get("error")]
        if wrong:
            QMessageBox.warning(self, title, "\n".join(wrong))
        return not wrong

    def start(self):
        self.ports.tidy()
        problem = self.ports.problem()
        if problem:
            self.ports.setFocus()
            return QMessageBox.warning(self, "Choose the Ports", problem)
        address = {name: url for url, name, _ in self._servers()}
        jobs = []
        for port in self.ports.chosen():
            tg, name = split_port(port)
            jobs.append((port, address.get(f"TG {tg}"), name))
        options = {key: value for key, value in (
            ("filter", self.filter.text().strip()), ("max_packets", self.packets.value()),
            ("max_seconds", self.seconds.value()), ("max_bytes_of_each", self.beginning.value())) if value}
        with_dpdk = known_ports(self._window)._with_dpdk

        def begin(job):
            port, server, name = job
            if port in with_dpdk:
                return {"error": "DPDK has this port, so Linux does not see its packets"}
            if not server:
                return {"error": "its server is not in the list on the left"}
            client = PacketCaptureClient(server)
            there = client.list_captures()      # an older server would ignore the filter
            if there.get("older"):
                return {"error": f"its server {OLDER}"}
            return there if there.get("error") else client.start_capture(name, **options)
        self._do("Starting…", lambda: side_by_side(begin, jobs), lambda answers: self._tell(
            "Capture Not Started", [port for port, *_ in jobs], answers))

    def stop(self):
        rows = [row for row in self.selected() if row["running"]]

        def end(row):
            return PacketCaptureClient(row["server"]).stop_capture(row["port"])

        def stopped(answers):
            self._tell("Capture Not Stopped", map(self._name_of, rows), answers)
            empty = [self._name_of(row) for row, answer in zip(rows, answers) if answer.get("packets") == 0]
            if empty:
                QMessageBox.information(
                    self, "Nothing Captured",
                    f"No packets on {'; '.join(empty)}.\n\nStreams that send or receive with DPDK do "
                    "not pass Linux, so a capture cannot see them. A filter can also leave out all packets.")
        self._do("Stopping…", lambda: side_by_side(end, rows), stopped)

    def save(self):
        rows = self.selected()
        if len(rows) == 1:
            path = self._where("Save Capture File", rows[0])
            jobs = path and [(rows[0], path)]
        else:
            folder = QFileDialog.getExistingDirectory(self, f"Save {len(rows)} Captures", DOWNLOADS)
            jobs = []
            for row in rows if folder else ():
                tg = server_name(self._window, row["server"]).split(" · ")[0].replace(" ", "")
                jobs.append((row, free_name(folder, f"{tg}_{os.path.basename(row['filepath'])}")))
        if jobs:
            self._fetch(jobs, lambda: self._say(
                f"Saved {jobs[0][1]}" if len(jobs) == 1 else f"Saved {len(jobs)} files in {folder}"))

    def _where(self, title, row):
        return QFileDialog.getSaveFileName(
            self, title, os.path.join(DOWNLOADS, os.path.basename(row["filepath"])),
            "PCAP Files (*.pcap)")[0]

    def _fetch(self, jobs, then):
        def work():
            answers = []
            for row, path in jobs:      # one by one: each can have 2 GB
                name = os.path.basename(path)
                answers.append(PacketCaptureClient(row["server"]).download_capture(
                    row["filepath"], path,
                    lambda percent, name=name: sip.isdeleted(self) or self.doing.emit(f"Saving {name}: {percent} %")))
            return answers
        self._do("Saving…", work, lambda answers: self._tell(
            "Not Saved", [self._name_of(row) for row, _ in jobs], answers) and then())

    def replay(self):
        row = self.selected()[0]
        if not row["size"] or row.get("packets") == 0:
            return QMessageBox.information(self, "Nothing to Replay", "This capture has no packets.")
        path = self._where("Save the Capture to Replay It", row)
        if path:
            self._fetch([(row, path)], lambda: self._window.add_replay_stream(path))

    def delete(self):
        rows = self.selected()
        which = (f"the capture of {self._name_of(rows[0])}" if len(rows) == 1 else
                 f"these {len(rows)} captures")
        if QMessageBox.question(
                self, "Delete Captures",
                f"Delete {which} from the server ({size_text(sum(row['size'] for row in rows))})? "
                "It can't be undone.", QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        servers = list(dict.fromkeys(row["server"] for row in rows))
        self._do("Deleting…", lambda: side_by_side(
            lambda server: PacketCaptureClient(server).delete_captures(
                row["filepath"] for row in rows if row["server"] == server), servers),
            lambda answers: self._tell(
                "Not Deleted", [server_name(self._window, server) for server in servers], answers))
