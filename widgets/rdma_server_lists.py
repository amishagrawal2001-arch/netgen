"""RDMA Devices and RDMA Jobs: what the selected servers have and run."""
from __future__ import annotations

from datetime import datetime
from html import escape
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PyQt5 import sip
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QFont
from PyQt5.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QHeaderView, QLabel, QMessageBox,
    QPushButton, QTableWidget, QTableWidgetItem, QTextEdit, QVBoxLayout,
    QWidget,
)

from utils.rdma_results import gid_rows, gid_text, is_number, why_failed
from widgets.rdma_run import (
    Tinted, answer_error, probe_url, remove_addresses, removal_error, request, tint,
)


class _ServerList(Tinted):
    """A window about some servers, with Refresh and Close. ``servers`` is
    [(url, label)]."""

    def __init__(self, title: str, servers: Sequence[Tuple[str, str]],
                 parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self._servers = list(servers)
        self._rows = QVBoxLayout(self)
        header = QHBoxLayout()
        self._last = QLabel()
        self._last.setStyleSheet("font-size: 10px;")
        header.addWidget(self._last)
        header.addStretch()
        refresh = QPushButton("Refresh")
        refresh.setMaximumWidth(90)
        refresh.clicked.connect(self.refresh)
        header.addWidget(refresh)
        self._rows.addLayout(header)
        self._buttons = QHBoxLayout()
        self._buttons.addStretch()
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        self._buttons.addWidget(close)

    def _get(self, url: str, then) -> None:
        def answered(data, err):
            if not sip.isdeleted(self):
                then(data or {}, answer_error(data, err))
        request("GET", url, None, answered, timeout=5)

    def _say_when(self, what: str) -> None:
        tint(self._last, "hint", f"{what} {datetime.now():%H:%M:%S}")

    def refresh(self) -> None:
        raise NotImplementedError


def _when(seconds: Any) -> str:
    """A time of day, with the date when it is not today."""
    if not is_number(seconds):
        return ""
    when = datetime.fromtimestamp(seconds)
    return f"{when:%H:%M:%S}" if when.date() == datetime.now().date() \
        else f"{when:%d %b %H:%M}"


# ─────────────────────────────────── devices


def _count(n: Any) -> str:
    """Limits of a card have up to 8 digits: 131,072 or 16.8M."""
    if not is_number(n):
        return "?"
    return f"{n / 1_000_000:.1f}M" if n >= 1_000_000 else f"{n:,}"


def _device_lines(d: Dict[str, Any], gids: Dict[Tuple[str, int], Any]) -> List[str]:
    """A card as text. ``gids`` has the GIDs of its ports with their index."""
    lines = [
        f"{d.get('name')}  "
        f"iface={'+'.join(d.get('net_ifaces') or []) or '(no netdev)'}  "
        f"vendor={d.get('vendor') or '-'}  "
        f"fw={d.get('fw_version') or '-'}"]
    if d.get("max_qp") is not None or d.get("max_cq") is not None:
        lines.append("  HCA caps:  " + "  ".join(
            f"{name}={_count(d.get(name))}" for name in
            ("max_qp", "max_qp_wr", "max_cq", "max_mr", "max_pd", "max_sge")))
    else:
        lines.append("  HCA caps:  (ibv_devinfo not available — install rdma-core)")
    for p in d.get("ports") or []:
        rows = gid_rows(p.get("gid_table") or gids.get((d.get("name"), p.get("port")))
                        or p.get("gids"))
        mtu = f"mtu={p['mtu']}B  " if p.get("mtu") else ""
        lines.append(
            f"  port {p.get('port')}  "
            f"state={p.get('state')}  "
            f"link={p.get('link_layer')}  "
            f"rate={p.get('rate')}  {mtu}"
            f"gids={len(rows)}")
        if rows and rows[0][0] is not None:
            lines.append("      GID index · type · address")
        lines += [f"      {gid_text(row)}" for row in rows[:32]]
        if len(rows) > 32:
            lines.append(f"      … +{len(rows) - 32} more")
    return lines


def _address_text(address: Dict[str, Any]) -> str:
    since = _when(address.get("applied_at"))
    return (f"{address.get('cidr')} on {address.get('iface')}, "
            + (f"set {since}" if since else "left behind"))


class RdmaDevicesDialog(_ServerList):
    """The RDMA cards of each server, with the index, type and address of each
    GID: the number that a test wants as GID index. Test addresses that a
    client left behind are listed too, and can be removed."""

    def __init__(self, servers: Sequence[Tuple[str, str]], parent: Optional[QWidget] = None):
        super().__init__("RDMA Devices", servers, parent)
        self.setGeometry(300, 300, 800, 540)
        self._views: Dict[str, QTextEdit] = {}
        for url, label in self._servers:
            row = QLabel(f"{label} ({url}):")
            row.setStyleSheet("font-weight: bold; font-size: 12px;")
            self._rows.addWidget(row)
            view = QTextEdit()
            view.setReadOnly(True)
            mono = QFont("Menlo")
            mono.setStyleHint(QFont.Monospace)
            view.setFont(mono)
            self._rows.addWidget(view, 1)
            self._views[url] = view
        self._addresses: Dict[str, List[Dict[str, Any]]] = {}
        self._remove_btn = QPushButton("Remove test addresses…")
        self._remove_btn.setToolTip(
            "Remove the test addresses that netgen has set on these servers.\n"
            "They stay when a client ends without removing them.")
        self._remove_btn.setEnabled(False)
        self._remove_btn.clicked.connect(self._on_remove)
        self._buttons.insertWidget(0, self._remove_btn)
        self._rows.addLayout(self._buttons)
        self.refresh()

    def refresh(self) -> None:
        self._say_when("Loading")
        for url, view in self._views.items():
            view.setPlainText("Loading…")
            self._ask(url, view)

    def _ask(self, url: str, view: QTextEdit) -> None:
        said = {"addresses": "", "devices": "Loading…", "tools": ""}
        gids: Dict[Tuple[str, int], Any] = {}

        def show(**new):
            said.update(new)
            bar = view.verticalScrollBar()
            place = bar.value()
            view.setPlainText("\n\n".join(filter(None, said.values())))
            bar.setValue(place)
            self._say_when("Loaded")

        def on_devices(data, error):
            devices = data.get("devices") or []
            if error:
                show(devices=f"Could not read the RDMA devices: {error}")
                return
            if not devices:
                show(devices="(no RDMA devices found on this TG — kernel "
                             "lacks RDMA support, or the container has no "
                             "/sys/class/infiniband mount)")
                return

            def show_devices():
                show(devices="\n".join(x for d in devices for x in _device_lines(d, gids)))

            def on_probe(card, answer, error):
                if not error:
                    gids[card] = answer.get("gids")
                    show_devices()
            show_devices()
            for d in devices:
                for p in d.get("ports") or []:
                    # Older servers give only the addresses here.
                    if not p.get("gid_table") and any(
                            not isinstance(g, dict) for g in p.get("gids") or []):
                        card = (d.get("name"), p.get("port"))
                        self._get(probe_url((url, *card)), lambda a, e, card=card:
                                  on_probe(card, a, e))

        def on_addresses(data, _error):
            # Older servers do not tell them.
            self._addresses[url] = found = data.get("addresses") or []
            self._remove_btn.setEnabled(any(self._addresses.values()))
            show(addresses="\n".join(["Test addresses of netgen:"] + [
                f"  {_address_text(a)}" for a in found]) if found else "")

        def on_tools(data, error):
            if error:
                show(tools=f"Could not ask for the perftest tools: {error}")
            elif not data.get("installed"):
                show(tools="[!] The perftest tools are not installed on this "
                           "server. Tools > RDMA > Setup RDMA installs them.")
            else:
                version = f" {data['version']}" if data.get("version") else ""
                show(tools=f"[ok] perftest{version} is installed.")
        self._get(f"{url}/api/rdma/devices", on_devices)
        self._get(f"{url}/api/rdma/test_ifaces/orphans", on_addresses)
        self._get(f"{url}/api/rdma/perftest/installed", on_tools)

    def _on_remove(self) -> None:
        labels = dict(self._servers)
        lines = [f"{labels[url]}: {_address_text(a)}"
                 for url, found in self._addresses.items() for a in found]
        if QMessageBox.question(
                self, "Remove test addresses",
                "Remove these test addresses?\n\n" + "\n".join(lines) + "\n\n"
                "Someone else may test over them now. Then that test fails.",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        # None: those without a record
        sets = {(url, a.get("state_id")) for url, found in self._addresses.items() for a in found}
        waiting, errors = len(sets), []
        self._remove_btn.setEnabled(False)

        def answered(url, data, err):
            nonlocal waiting
            waiting -= 1
            error = removal_error(data, err)
            if error:
                errors.append(f"{labels[url]}: {error}")
            if waiting or sip.isdeleted(self):
                return
            if errors:
                QMessageBox.warning(self, "Remove test addresses",
                                    "Could not remove all of them: " + "; ".join(errors))
            self.refresh()
        for url, state_id in sets:
            remove_addresses(url, state_id, lambda data, err, url=url: answered(url, data, err))


# ─────────────────────────────────── jobs

_COLUMNS = ("Server", "State", "Role", "Test", "Card", "Partner", "Port", "Started", "Result")
_SIGTERM = -15


def _job_cells(job: Dict[str, Any]) -> List[str]:
    """State … Result of a perftest job."""
    rc = job.get("returncode")
    if job.get("running"):
        state = "running"
    elif job.get("stopped") or (rc == _SIGTERM and not str(
            job.get("error")).startswith("Timed out")):
        state = "stopped"
    else:
        state = "done" if rc == 0 else "failed" if rc is None else f"failed (rc={rc})"
    values = [(job.get(name), unit) for name, unit in (
        ("final_bw_avg_gbps", "{:g} Gbps"), ("final_msg_rate_mpps", "{:g} Mpps"),
        ("final_lat_avg_us", "avg {:g} µs"), ("final_lat_p99_us", "p99 {:g} µs"))]
    result = ", ".join(unit.format(value) for value, unit in values if is_number(value))
    if state.startswith("failed"):
        result = why_failed(job)
    return [str(x) if x not in (None, "") else "-" for x in (
        state, job.get("role"), job.get("test"), job.get("device"),
        job.get("peer_addr"), job.get("listen_port"), _when(job.get("started_at")), result)]


class RdmaJobsDialog(_ServerList):
    """The perftest jobs of the servers, whoever started them. One that nobody
    ends any more, after a crash of a client, can be stopped here."""

    def __init__(self, servers: Sequence[Tuple[str, str]], parent: Optional[QWidget] = None):
        super().__init__("RDMA perftest Jobs", servers, parent)
        self.setGeometry(320, 320, 980, 540)
        self._jobs: Dict[str, List[dict]] = {}
        self._said: Dict[str, str] = {}
        self._status = QLabel()
        self._status.setWordWrap(True)
        self._rows.addWidget(self._status)
        self._table = QTableWidget(0, len(_COLUMNS))
        self._table.setHorizontalHeaderLabels(_COLUMNS)
        self._table.verticalHeader().setVisible(False)
        self._table.setEditTriggers(QTableWidget.NoEditTriggers)
        self._table.setSelectionBehavior(QAbstractItemView.SelectRows)
        head = self._table.horizontalHeader()
        head.setSectionResizeMode(QHeaderView.ResizeToContents)
        head.setStretchLastSection(True)
        self._table.itemSelectionChanged.connect(self._on_selection)
        self._rows.addWidget(self._table, 1)
        self._stop_btn = QPushButton("Stop selected")
        self._stop_btn.setToolTip("Stop the selected tests that still run.")
        self._stop_btn.clicked.connect(self._on_stop)
        self._buttons.insertWidget(0, self._stop_btn)
        self._rows.addLayout(self._buttons)
        self._on_selection()
        self.refresh()

    def refresh(self) -> None:
        self._say_when("Loading")
        for url, label in self._servers:
            def answered(data, error, url=url, label=label):
                jobs = [] if error else data.get("jobs") or []
                self._jobs[url] = jobs
                self._said[url] = (f"Could not read the jobs of {label}: {error}" if error
                                   else "" if jobs else f"No perftest jobs on {label}.")
                self._fill()
            self._get(f"{url}/api/rdma/perftest/jobs", answered)

    def _fill(self) -> None:
        self._say_when("Loaded")
        said = [text for text in self._said.values() if text]
        tint(self._status, "hint", escape(" ".join(said)))
        self._status.setVisible(bool(said))
        chosen = {job.get("job_id") for _url, job in self._selected()}
        rows = [(url, label, job) for url, label in self._servers
                for job in self._jobs.get(url) or []]
        # What runs comes first, the newest on top.
        rows.sort(key=lambda r: (not r[2].get("running"), -(r[2].get("started_at") or 0)))
        self._table.blockSignals(True)
        self._table.setRowCount(0)
        self._table.setRowCount(len(rows))
        for n, (url, label, job) in enumerate(rows):
            for column, text in enumerate([label, *_job_cells(job)]):
                item = QTableWidgetItem(text)
                item.setToolTip(url if not column else text)
                self._table.setItem(n, column, item)
            self._table.item(n, 0).setData(Qt.UserRole, (url, job))
            if job.get("job_id") in chosen:
                for column in range(len(_COLUMNS)):
                    self._table.item(n, column).setSelected(True)
        self._table.blockSignals(False)
        self._on_selection()

    def _selected(self) -> List[Tuple[str, dict]]:
        rows = sorted({i.row() for i in self._table.selectedItems()})
        return [self._table.item(row, 0).data(Qt.UserRole) for row in rows]

    def _on_selection(self) -> None:
        self._stop_btn.setEnabled(any(job.get("running") for _url, job in self._selected()))

    def _on_stop(self) -> None:
        jobs = [(url, job["job_id"]) for url, job in self._selected()
                if job.get("running") and job.get("job_id")]
        if not jobs:
            return
        what = "this test" if len(jobs) == 1 else f"these {len(jobs)} tests"
        if QMessageBox.question(
                self, "Stop RDMA tests",
                f"Stop {what}?\n\nNetgen can't tell who started a test. It may belong "
                "to someone else who uses this server.",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        waiting = len(jobs)
        errors: List[str] = []

        def answered(data, err):
            nonlocal waiting
            waiting -= 1
            error = answer_error(data, err)
            if error:
                errors.append(error)
            if waiting or sip.isdeleted(self):
                return
            if errors:
                QMessageBox.warning(self, "Stop RDMA tests",
                                    "Could not stop all of them: " + "; ".join(errors))
            self.refresh()
        for url, job_id in jobs:
            request("POST", f"{url}/api/rdma/perftest/stop",
                    {"job_id": job_id, "forget_pair": True}, answered)
