"""Add TGEN Chassis dialog — Spirent-style history + connect form.

Replaces the legacy two-step QInputDialog flow (address, port) with a
persistent chassis manager:

  - Top: recent connections list — address, label, port, last-connected
    timestamp, reachable LED. Double-click to connect.
  - Middle: connection form (address / port / label / HTTPS / auth
    token) — pre-fills when a history row is selected.
  - Buttons: Connect, Test All, Remove, Cancel.

History lives at ~/.netgen/chassis_history.json (auto-created). Format:

  [
    {
      "address": "tgen-1",
      "port": 5050,
      "label": "Lab 4 (Mellanox CX-7)",
      "scheme": "http",
      "auth_token": "",          # never persisted — kept blank
      "last_connected": "2026-05-16T20:14:31",
      "connect_count": 12
    },
    ...
  ]

Auth tokens are NOT persisted — re-entered per session. Everything
else is plain JSON so it survives client upgrades / reinstalls.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime
from typing import Optional

logger = logging.getLogger(__name__)

from PyQt5.QtCore import Qt, QThread, QUrl, pyqtSignal
from PyQt5.QtGui import QColor, QDesktopServices, QFont
from PyQt5.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QGridLayout, QGroupBox,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox,
    QPushButton, QSpinBox, QTableWidget, QTableWidgetItem, QVBoxLayout,
    QAbstractItemView,
)

from traffic_client.dpdk_menu_actions import _DpdkApiWorker, short_error
from utils import server_login
from utils.server_errors import body_reason


# ---------------------------------------------------------------------------
# History persistence
# ---------------------------------------------------------------------------


HISTORY_DIR = os.path.join(os.path.expanduser("~"), ".netgen")
HISTORY_FILE = os.path.join(HISTORY_DIR, "chassis_history.json")


def _load_history() -> list:
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, list):
            return [e for e in data if isinstance(e, dict) and e.get("address")]
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return []


def _save_history(entries: list) -> None:
    try:
        os.makedirs(HISTORY_DIR, exist_ok=True)
        # Never persist auth tokens
        clean = []
        for e in entries:
            ec = dict(e)
            ec["auth_token"] = ""
            clean.append(ec)
        with open(HISTORY_FILE, "w", encoding="utf-8") as fh:
            json.dump(clean, fh, indent=2)
    except OSError:
        pass


def record_connection(
    address: str,
    port: int,
    label: str = "",
    scheme: str = "http",
) -> None:
    """Bump or insert an entry after a successful connect."""
    entries = _load_history()
    now = datetime.now().isoformat(timespec="seconds")
    addr_norm = (address or "").strip().lower()
    for e in entries:
        if e.get("address", "").lower() == addr_norm and int(e.get("port", 0)) == int(port):
            e["last_connected"] = now
            e["connect_count"] = int(e.get("connect_count", 0)) + 1
            if label:
                e["label"] = label
            e["scheme"] = scheme
            break
    else:
        entries.insert(0, {
            "address": address,
            "port": port,
            "label": label,
            "scheme": scheme,
            "auth_token": "",
            "last_connected": now,
            "connect_count": 1,
        })
    # Cap to 50 entries; sort by last_connected desc
    entries.sort(key=lambda x: x.get("last_connected", ""), reverse=True)
    _save_history(entries[:50])


# ---------------------------------------------------------------------------
# Background reachability probe
# ---------------------------------------------------------------------------


class ReachabilityWorker(QThread):
    """Probes /api/health (reachability + version) and, when reachable,
    /api/admin/health (service-health verdict) for a list of
    (row, full_url) tuples concurrently.

    Result signal: (row, ok, detail, netgen_version, health, issues).
      • ok      — /api/health returned 200
      • version — netgen_version from /api/health (0.2.12+, else "?")
      • health  — "healthy" | "degraded" | "" (unknown / pre-0.2.32 /
                  auth-gated admin endpoint)
      • issues  — "; "-joined human-readable degraded reasons, or ""
    """

    result = pyqtSignal(int, bool, str, str, str, str)  # row, ok, detail, ver, health, issues

    def __init__(self, targets: list):
        super().__init__()
        self.targets = list(targets)  # [(row_idx, full_url), ...]
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        try:
            import requests
        except Exception as e:
            for row, _ in self.targets:
                self.result.emit(row, False, f"requests missing: {e}", "?", "", "")
            return
        for row, url in self.targets:
            if self._stop:
                return
            ok, detail, ver, health, issues = False, "", "?", "", ""
            try:
                r = requests.get(f"{url}/api/health", timeout=3)
                ok = r.status_code == 200
                detail = f"HTTP {r.status_code}"
                if ok:
                    try:
                        body = r.json()
                        # netgen_version landed in /api/health in 0.2.12;
                        # older servers don't include the field → keep "?"
                        ver = str(body.get("netgen_version", "?") or "?")
                    except Exception:
                        pass
                    # Service-health verdict (added to /api/admin/health in
                    # 0.2.32). Best-effort: a pre-0.2.32 server, or one that
                    # auth-gates /api/admin/*, just leaves health="" → the
                    # table shows "—" and the LED stays green-on-reachable.
                    try:
                        hr = requests.get(f"{url}/api/admin/health", timeout=4)
                        if hr.status_code == 200:
                            hb = hr.json()
                            health = str(hb.get("health", "") or "")
                            iss = hb.get("issues") or []
                            issues = "; ".join(iss) if isinstance(iss, list) else str(iss)
                    except Exception:
                        pass
            except Exception as e:
                detail = str(e).split("\n", 1)[0][:80]
            self.result.emit(row, ok, detail, ver, health, issues)


# ---------------------------------------------------------------------------
# Dialog
# ---------------------------------------------------------------------------


class AddTGenDialog(QDialog):
    """Spirent-style chassis manager.

    Returns a list of selected connections in `chosen_connections`. The
    list is empty when the user only edited history without choosing
    to connect (e.g. clicked Save to History a few times then Close).
    Each entry: {url, label, auth_token, address, port, scheme}.

    Legacy single-target attributes (`chosen_url`, `chosen_label`,
    `chosen_auth`) are populated from the first entry of the list so
    callers from earlier in this branch keep working unchanged.
    """

    # v0.5.16: emitted when /api/system/reboot returned 200. Carries
    # the chassis address (host:port). The main window listens and
    # marks the server offline immediately so pollers stop spamming
    # the dead host while it reboots (3-5 min window). Without this,
    # operators saw "app started freezing intermittently and server
    # status still shows green" — the status LED only flipped after
    # the periodic health poll's fail-count threshold (~60s post-
    # reboot), and stats pollers kept burning 7s per request retrying
    # against the unreachable server.
    server_rebooted = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Add TGEN Chassis")
        self.setMinimumSize(760, 600)

        self._entries: list = _load_history()
        self._worker: Optional[ReachabilityWorker] = None

        # Multi-target result list — one entry per chassis the user
        # wants to connect to. Empty when user closed without
        # connecting (e.g. just added to history).
        self.chosen_connections: list = []

        # Back-compat shims — first chosen_connections entry mirrored here
        self.chosen_url: Optional[str] = None
        self.chosen_label: str = ""
        self.chosen_auth: str = ""
        self.chosen_address: str = ""
        self.chosen_port: int = 5050
        self.chosen_scheme: str = "http"

        self._build_ui()
        self._populate_history_table()
        # Auto-probe reachability on open — operators expect to see live LEDs
        # without having to click anything.
        if self._entries:
            self._start_reachability_probe()

    # -- UI build ------------------------------------------------------------

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)

        intro = QLabel(
            "Pick a chassis from your recent connections, or enter a new "
            "one below. Double-click a row to connect immediately."
        )
        intro.setWordWrap(True)
        root.addWidget(intro)

        # History table
        hist_box = QGroupBox("Recent connections")
        hb = QVBoxLayout(hist_box)
        # 8 columns: LED, Address, Port, Label, Version, Health, Last, Count.
        # Version (col 4) is the netgen_version from /api/health (0.2.12+).
        # Health (col 5) is the service-health verdict from
        # /api/admin/health (0.2.32+): Healthy / Degraded(+reasons) / —.
        # Both are populated by ReachabilityWorker on probe.
        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels([
            "●", "Address", "Port", "Label", "Version", "Health", "Last connected", "× connects",
        ])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        # ExtendedSelection = Ctrl/Shift-click for multi-select. Lets the
        # operator pick 3-4 chassis from history and Connect them all in
        # one shot.
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        h = self.table.horizontalHeader()
        h.setSectionResizeMode(0, QHeaderView.Fixed)
        h.setSectionResizeMode(1, QHeaderView.Stretch)
        h.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        h.setSectionResizeMode(3, QHeaderView.Stretch)
        h.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        h.setSectionResizeMode(5, QHeaderView.ResizeToContents)   # Health
        h.setSectionResizeMode(6, QHeaderView.ResizeToContents)
        h.setSectionResizeMode(7, QHeaderView.ResizeToContents)
        self.table.setColumnWidth(0, 28)
        self.table.itemSelectionChanged.connect(self._on_row_selected)
        self.table.itemDoubleClicked.connect(self._on_row_double_clicked)
        hb.addWidget(self.table)

        hist_btns = QGridLayout()
        self.connect_selected_btn = QPushButton("Connect Selected")
        self.connect_selected_btn.setToolTip(
            "Connect to every chassis selected in the table above. "
            "Ctrl/Shift-click to select multiple rows."
        )
        self.connect_selected_btn.clicked.connect(self._connect_selected_from_history)
        # Open the server's /admin web console for the highlighted chassis
        # (or the chassis currently in the connection form). Auth-exempt
        # endpoint, so it works against any reachable netgen-server
        # without needing a token. Opens in the user's default browser.
        self.open_admin_btn = QPushButton("Open Admin Console")
        self.open_admin_btn.setToolTip(
            "Open http://<chassis>:<port>/admin in your default browser. "
            "Uses the highlighted row, or the chassis in the form below "
            "if no row is selected."
        )
        self.open_admin_btn.clicked.connect(self._open_admin_console)
        self.remove_btn = QPushButton("Remove from history")
        self.remove_btn.clicked.connect(self._remove_selected_from_history)
        self.test_btn = QPushButton("Test all")
        self.test_btn.clicked.connect(self._start_reachability_probe)
        # v0.5.3: Restart TGEN Service + Reboot Physical Server moved
        # here from the Server menu. They're chassis-specific actions
        # — operators looking at the chassis health table are the
        # same people wanting to restart / reboot. The Server menu's
        # online-state actions are unrelated and stay there.
        # Both default to selecting a row; if nothing's selected the
        # handler shows a friendly "pick a chassis first" hint
        # instead of a confusing no-op.
        self.restart_btn = QPushButton("Restart TGEN Service")
        self.restart_btn.setToolTip(
            "systemctl restart netgen-server on the selected chassis. "
            "Uses POST /api/system/restart_service (v0.5.3+); falls "
            "back to SSH for older servers."
        )
        self.restart_btn.clicked.connect(self._restart_tgen_service)
        self.reboot_btn = QPushButton("Reboot Physical Server")
        self.reboot_btn.setToolTip(
            "Physical host reboot. Uses POST /api/system/reboot "
            "(v0.5.2+); falls back to SSH for older servers."
        )
        self.reboot_btn.clicked.connect(self._reboot_physical_server)
        # Two rows: in one the names of the buttons were cut off.
        for n, button in enumerate((
                self.connect_selected_btn, self.remove_btn, self.test_btn,
                self.open_admin_btn, self.restart_btn, self.reboot_btn)):
            hist_btns.addWidget(button, n // 3, n % 3)
        hist_btns.setColumnStretch(3, 1)
        hb.addLayout(hist_btns)

        root.addWidget(hist_box, 1)

        # Form
        form_box = QGroupBox("Connect to")
        form = QFormLayout(form_box)

        self.address_in = QLineEdit()
        self.address_in.setPlaceholderText("tgen-1  or  192.0.2.10")
        form.addRow("Address:", self.address_in)

        port_row = QHBoxLayout()
        self.port_in = QSpinBox()
        self.port_in.setRange(1, 65535)
        self.port_in.setValue(5050)
        port_row.addWidget(self.port_in)
        self.https_cb = QCheckBox("Use HTTPS")
        port_row.addWidget(self.https_cb)
        port_row.addStretch(1)
        form.addRow("Port:", port_row)

        self.label_in = QLineEdit()
        self.label_in.setPlaceholderText("(optional — \"Lab 4 Mellanox CX-7\")")
        form.addRow("Label:", self.label_in)

        self.auth_in = QLineEdit()
        self.auth_in.setEchoMode(QLineEdit.Password)
        self.auth_in.setPlaceholderText("(only if NETGEN_AUTH_TOKEN is set on server)")
        form.addRow("Auth token:", self.auth_in)

        self.status_lbl = QLabel(" ")
        self.status_lbl.setStyleSheet("color:#475569; font-size:11px;")
        form.addRow(self.status_lbl)

        root.addWidget(form_box)

        # Bottom buttons. Four actions, plus Close:
        #
        #   Save to History       — form → history, no tree, no connect, stays
        #                          open. For pre-staging chassis you might
        #                          someday connect to.
        #
        #   Add Without Connecting     — form → history + main TGen tree on the
        #                          left, marked offline. No immediate connect
        #                          attempt — the periodic health worker will
        #                          flip it online once it can reach the box.
        #                          Stays open so you can queue several.
        #
        #   Connect && Add       — form → history + tree + immediate connect.
        #                          Closes the dialog. Common single-shot case.
        #
        #   Close                — exits with any queued tree-adds applied;
        #                          Save to History rows already persisted to
        #                          disk regardless.
        btns = QDialogButtonBox(QDialogButtonBox.Close)
        self.add_history_btn = QPushButton("Save to History")
        self.add_history_btn.setToolTip(
            "Save the chassis above to your history list. No tree entry, "
            "no connect attempt. Useful for building up a list of known "
            "chassis before deciding which to add to your workspace."
        )
        self.add_history_btn.clicked.connect(self._add_to_history_only)
        btns.addButton(self.add_history_btn, QDialogButtonBox.ActionRole)

        self.add_tree_btn = QPushButton("Add Without Connecting")
        self.add_tree_btn.setToolTip(
            "Add the chassis above to your TGen tree (left pane) without "
            "connecting. The entry appears offline; the periodic health "
            "worker will flip it online once /api/health responds. "
            "Stays open so you can queue several before closing."
        )
        self.add_tree_btn.clicked.connect(self._add_to_tree_only)
        btns.addButton(self.add_tree_btn, QDialogButtonBox.ActionRole)

        self.connect_btn = QPushButton("Connect && Add")
        self.connect_btn.setDefault(True)
        self.connect_btn.setToolTip(
            "Save to history AND add to TGen List AND mark as online so "
            "the periodic worker probes immediately. Closes the dialog. "
            "(For multiple chassis, use 'Connect Selected' in the table "
            "area above, or 'Add Without Connecting' repeatedly then Close.)"
        )
        self.connect_btn.clicked.connect(self._do_connect)
        btns.addButton(self.connect_btn, QDialogButtonBox.AcceptRole)

        btns.rejected.connect(self._close_with_queued)
        root.addWidget(btns)

        # The buttons for a server of the history need one that is selected.
        self.table.itemSelectionChanged.connect(self._update_connect_selected_btn)
        self._asking = False        # a restart or reboot has no answer yet
        self._update_connect_selected_btn()

    # -- History table -------------------------------------------------------

    def _populate_history_table(self) -> None:
        self.table.setRowCount(0)
        for i, e in enumerate(self._entries):
            self.table.insertRow(i)
            led = QTableWidgetItem("?")
            led.setTextAlignment(Qt.AlignCenter)
            led.setForeground(QColor("#9ca3af"))
            led.setToolTip("Reachability unknown — click Test all")
            self.table.setItem(i, 0, led)
            self.table.setItem(i, 1, QTableWidgetItem(e.get("address", "")))
            self.table.setItem(i, 2, QTableWidgetItem(str(e.get("port", 5050))))
            self.table.setItem(i, 3, QTableWidgetItem(e.get("label", "")))
            # Version column starts as "?" — ReachabilityWorker fills
            # it in from /api/health's netgen_version field on probe.
            ver_item = QTableWidgetItem("?")
            ver_item.setTextAlignment(Qt.AlignCenter)
            ver_item.setForeground(QColor("#9ca3af"))
            ver_item.setToolTip("Server version — populated by the reachability probe")
            self.table.setItem(i, 4, ver_item)
            # Health (col 5) — service-health verdict, filled by the probe.
            health_item = QTableWidgetItem("—")
            health_item.setTextAlignment(Qt.AlignCenter)
            health_item.setForeground(QColor("#9ca3af"))
            health_item.setToolTip("Service health — populated by the reachability probe")
            self.table.setItem(i, 5, health_item)
            last = e.get("last_connected", "")
            self.table.setItem(i, 6, QTableWidgetItem(_pretty_age(last)))
            self.table.setItem(i, 7, QTableWidgetItem(str(e.get("connect_count", 0))))

    def _on_row_selected(self) -> None:
        # Auto-fill form from the first selected row. With multi-select
        # this isn't precisely "the" selected row, but it's a useful hint
        # that lets the operator tweak the form (e.g. change port) before
        # clicking Save to History.
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        i = rows[0].row()
        if i < 0 or i >= len(self._entries):
            return
        e = self._entries[i]
        # A token typed for the server in the form is not for this one.
        form = self._form_url()
        if form and form != _entry_url(e):
            self.auth_in.clear()
        self.address_in.setText(e.get("address", ""))
        try:
            self.port_in.setValue(int(e.get("port", 5050)))
        except (TypeError, ValueError):
            self.port_in.setValue(5050)
        self.label_in.setText(e.get("label", ""))
        self.https_cb.setChecked(e.get("scheme", "http") == "https")
        # Don't restore auth token — never persisted.

    def _update_connect_selected_btn(self) -> None:
        count = len(self.table.selectionModel().selectedRows())
        self.connect_selected_btn.setEnabled(count > 0)
        self.remove_btn.setEnabled(count > 0)
        self.restart_btn.setEnabled(count > 0 and not self._asking)
        self.reboot_btn.setEnabled(count > 0 and not self._asking)
        if count <= 1:
            self.connect_selected_btn.setText("Connect Selected")
        else:
            self.connect_selected_btn.setText(f"Connect {count} Selected")

    def _on_row_double_clicked(self, _item) -> None:
        # Same effect as clicking Connect with the selected row pre-filled.
        # Always treats double-click as a single-chassis connect — operator
        # used the "Connect Selected" button explicitly if they meant the
        # multi-select case.
        self._on_row_selected()
        self._do_connect()

    def _open_admin_console(self) -> None:
        """Open the /admin web portal for the highlighted (or form-entered)
        chassis in the user's default browser.

        Resolution order:
          1. Exactly one row selected in the table → that row's URL
          2. More than one row selected → ambiguous; first selected row
             with a confirm-style status note
          3. No row selected → form's address + port (after parsing to
             handle pasted host:port or http://host:port forms)

        /admin is auth-exempt on every netgen-server build so the
        operator doesn't need to type a token first. If the server is
        unreachable the browser shows its own connection-failed page —
        we don't pre-probe to avoid a UI delay on the click.
        """
        url = ""
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        if len(rows) >= 1:
            i = rows[0].row()
            if 0 <= i < len(self._entries):
                e = self._entries[i]
                addr = e.get("address", "")
                if addr:
                    url = _entry_url(e)
                if len(rows) > 1:
                    self.status_lbl.setText(
                        f"Multiple rows selected — opening admin for {addr} only."
                    )
        if not url:
            url = self._form_url()
            if not url:
                QMessageBox.warning(
                    self, "No chassis",
                    "Select a row in the table above, or enter a chassis "
                    "address in the form below."
                )
                return

        admin_url = f"{url}/admin"
        ok = QDesktopServices.openUrl(QUrl(admin_url))
        if ok:
            self.status_lbl.setText(f"Opened {admin_url} in your default browser.")
        else:
            QMessageBox.warning(
                self, "Could not open browser",
                f"QDesktopServices.openUrl returned false for {admin_url}.\n\n"
                "Copy the URL manually:"
            )

    def _selected_entry(self) -> Optional[dict]:
        """Read the selected row's entry from self._entries. Returns
        None if no row is selected. Used by Restart / Reboot —
        operator's friendly variant of 'pick a chassis first'."""
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return None
        i = rows[0].row()
        if i < 0 or i >= len(self._entries):
            return None
        return self._entries[i]

    def _entry_to_api_base(self, e: dict) -> str:
        """Compose http(s)://addr:port/api base URL from a history
        entry. Used by Restart / Reboot to hit the v0.5.2+ HTTP
        endpoints."""
        scheme = e.get("scheme", "http")
        address = e.get("address", "")
        port = int(e.get("port", 5050)) if e.get("port") else 5050
        return f"{scheme}://{address}:{port}"

    def _send(self, e: dict, path: str, delay_s: int, doing: str, answered) -> None:
        """POST a restart or a reboot in a thread, one at a time.
        ``answered(status_code, reason)`` gives the text for the status line;
        the code is 0 when the server did not answer."""
        self._asking = True
        self._update_connect_selected_btn()
        self.status_lbl.setText(doing)
        worker = _DpdkApiWorker("POST", f"{self._entry_to_api_base(e)}{path}",
                                json={"delay_s": delay_s}, timeout=5)

        def done(data, err):
            self._asking = False
            self._update_connect_selected_btn()
            code = 0 if err else data["_status_code"]
            text = answered(code, short_error(err) or body_reason(data, code))
            self.status_lbl.setText(text)
            if code != 200 and not self.isVisible():
                # The user closed the window. He has to know it all the same.
                QMessageBox.warning(self.parent(), self.windowTitle(), text)

        worker.done.connect(done)
        worker.start()

    def _restart_tgen_service(self) -> None:
        """v0.5.3: Restart TGEN Service moved from Server menu to
        the AddTGenDialog. POST /api/system/restart_service first
        (no SSH credentials needed for v0.5.3+ servers); fall back
        to SSH on 404 (pre-v0.5.3 server).

        Confirmation is intentionally light — the operator already
        had to pick a row to enable this. A full QMessageBox-with-
        warning is overkill for a netgen-server restart (the
        original Server-menu version was modelled after the
        physical-reboot path which DOES warrant a strong warning).
        """
        e = self._selected_entry()
        if e is None:
            self.status_lbl.setText(
                "Pick a chassis row first, then click Restart."
            )
            return
        addr = e.get("address", "")
        port = e.get("port", 5050)
        ret = QMessageBox.question(
            self, "Restart TGEN Service",
            f"Restart netgen-server on {addr}:{port}?\n\n"
            f"This stops all running streams and bounces the "
            f"service. It comes back online in a few seconds.",
            QMessageBox.Yes | QMessageBox.No,
        )
        if ret != QMessageBox.Yes:
            return

        def answered(status_code, reason) -> str:
            if status_code == 200:
                return (f"✓ Restart scheduled on {addr}:{port} — "
                        f"service will be back in ~5s")
            if status_code == 404:
                return (f"⚠ {addr}:{port} is on a pre-v0.5.3 server "
                        f"(no /api/system/restart_service). Upgrade the "
                        f"server to v0.5.3+ for the no-SSH restart.")
            return f"✗ {addr}:{port}: {reason}"

        self._send(e, "/api/system/restart_service", 2,
                   f"Asking {addr}:{port} to restart its service...", answered)

    def _reboot_physical_server(self) -> None:
        """v0.5.3: Reboot Physical Server moved from Server menu
        to the AddTGenDialog. POST /api/system/reboot (v0.5.2+);
        operator confirmation matches the strong warning of the
        original Server-menu version because a physical reboot is
        much more destructive than a service restart."""
        e = self._selected_entry()
        if e is None:
            self.status_lbl.setText(
                "Pick a chassis row first, then click Reboot."
            )
            return
        addr = e.get("address", "")
        port = e.get("port", 5050)
        ret = QMessageBox.warning(
            self, "Confirm Physical Server Reboot",
            f"⚠ This will REBOOT the entire physical chassis at "
            f"{addr}:{port}.\n\n"
            f"All streams stop. All network connections drop. "
            f"The host takes 3-5 minutes to come back online.\n\n"
            f"Proceed?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if ret != QMessageBox.Yes:
            return

        def answered(status_code, reason) -> str:
            if status_code == 200:
                # v0.5.16: tell the main window this host is going
                # away so pollers stop hitting it. Without this the
                # status LED stays green for ~60s (until the health
                # fail-count threshold kicks in) and stats workers
                # pile up issuing 7s-retrying requests to the dead
                # host, causing intermittent UI freezing.
                try:
                    self.server_rebooted.emit(f"{addr}:{port}")
                except Exception as exc:
                    logger.debug(
                        f"[REBOOT] server_rebooted signal emit failed: {exc}"
                    )
                return (f"✓ Reboot scheduled on {addr}:{port} in 5s. "
                        f"Wait 3-5 minutes before reconnecting.")
            if status_code == 404:
                return (f"⚠ {addr}:{port} is on a pre-v0.5.2 server "
                        f"(no /api/system/reboot). Upgrade the server "
                        f"to v0.5.2+ for the no-SSH reboot path.")
            return f"✗ {addr}:{port}: {reason}"

        self._send(e, "/api/system/reboot", 5,
                   f"Asking {addr}:{port} to reboot...", answered)

    def _remove_selected_from_history(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        i = rows[0].row()
        if i < 0 or i >= len(self._entries):
            return
        e = self._entries[i]
        ret = QMessageBox.question(
            self, "Remove from history",
            f"Remove {e.get('address')}:{e.get('port')} from history?\n"
            "This does not affect connected servers.",
            QMessageBox.Yes | QMessageBox.No,
        )
        if ret != QMessageBox.Yes:
            return
        del self._entries[i]
        _save_history(self._entries)
        # v0.4.7: surgical removeRow(i) instead of
        # _populate_history_table(). The repopulate path setRowCount(0)s
        # the whole table and rebuilds every row from scratch, which
        # silently wipes the LED / version / health columns on every
        # other row — those values live only in the QTableWidget items
        # (the probe slots populate them post-construction), not in
        # `self._entries`. Operator-reported: "when i removed TGen
        # from the Add TGen chassis, other chassis lost the connection
        # status". The right semantic: remove ONE row, leave the rest
        # untouched. removeRow auto-shifts subsequent row indices down
        # by one, which is exactly what we want here.
        self.table.removeRow(i)

    # -- Reachability probe --------------------------------------------------

    def _start_reachability_probe(self) -> None:
        if self._worker and self._worker.isRunning():
            return
        targets = []
        for i, e in enumerate(self._entries):
            scheme = e.get("scheme", "http")
            targets.append((i, f"{scheme}://{e.get('address')}:{int(e.get('port', 5050))}"))
            led = self.table.item(i, 0)
            if led:
                led.setText("…")
                led.setForeground(QColor("#9ca3af"))
                led.setToolTip("Probing…")
        if not targets:
            return
        self.test_btn.setEnabled(False)
        self.status_lbl.setText(f"Probing {len(targets)} chassis...")
        self._worker = ReachabilityWorker(targets)
        self._worker.result.connect(self._on_probe_result)
        self._worker.finished.connect(self._on_probe_finished)
        self._worker.start()

    def _on_probe_result(self, row: int, ok: bool, detail: str, ver: str = "?",
                         health: str = "", issues: str = "") -> None:
        led = self.table.item(row, 0)
        ver_item = self.table.item(row, 4)
        health_item = self.table.item(row, 5)
        if not led:
            return
        degraded = ok and (health == "degraded")
        if not ok:
            # Unreachable → red ✗
            led.setText("✗")
            led.setForeground(QColor("#dc2626"))
            led.setToolTip(f"Unreachable — {detail}")
        elif degraded:
            # Reachable but service-degraded → amber ▲
            led.setText("▲")
            led.setForeground(QColor("#d97706"))
            led.setToolTip(f"Degraded — {issues or 'a subsystem is unhealthy'}")
        else:
            # Reachable + healthy (or pre-0.2.32 server w/o verdict) → green ✓
            led.setText("✓")
            led.setForeground(QColor("#15803d"))
            led.setToolTip(f"Online — {detail}")

        # Health column (col 5)
        if health_item is not None:
            if not ok:
                health_item.setText("Offline")
                health_item.setForeground(QColor("#9ca3af"))
                health_item.setToolTip("Server unreachable")
            elif degraded:
                health_item.setText("Degraded")
                health_item.setForeground(QColor("#d97706"))
                health_item.setToolTip(issues or "A subsystem is unhealthy")
            elif health == "healthy":
                health_item.setText("Healthy")
                health_item.setForeground(QColor("#15803d"))
                health_item.setToolTip("All subsystems OK")
            else:
                # Reachable but no verdict (server < 0.2.32, or /api/admin
                # auth-gated) — show a neutral dash, keep the LED green.
                health_item.setText("—")
                health_item.setForeground(QColor("#9ca3af"))
                health_item.setToolTip(
                    "Service-health verdict unavailable (server older than "
                    "0.2.32, or /api/admin/health requires auth)"
                )
        if ver_item is not None:
            ver_item.setText(ver or "?")
            # Different shades for known / unknown / unreachable so the
            # operator can scan the column quickly. Question-mark
            # response means "server is up but on a version that
            # doesn't expose netgen_version in /api/health" — older
            # than 0.2.12.
            if not ok:
                ver_item.setForeground(QColor("#9ca3af"))   # grey — no data
                ver_item.setToolTip("Server unreachable; version unknown")
            elif ver == "?" or ver == "unknown":
                ver_item.setForeground(QColor("#d97706"))   # amber — old server
                ver_item.setToolTip(
                    "Server reachable but doesn't expose version "
                    "(running 0.2.11 or older; netgen_version landed "
                    "in /api/health in 0.2.12)"
                )
            else:
                ver_item.setForeground(QColor("#0f172a"))   # normal text
                ver_item.setToolTip(f"netgen-server {ver}")

    def _on_probe_finished(self) -> None:
        self.test_btn.setEnabled(True)
        self.status_lbl.setText(" ")

    # -- Form-side actions ---------------------------------------------------

    def _form_server(self) -> tuple:
        """(address, port) in the form. The address can be pasted with
        http:// in front and the port behind."""
        address = (self.address_in.text() or "").strip()
        address = re.sub(r"^https?://", "", address, flags=re.I).rstrip("/")
        port = int(self.port_in.value())
        if ":" in address and not address.endswith("]"):
            host, _, port_str = address.rpartition(":")
            try:
                port = int(port_str)
                address = host
            except ValueError:
                pass
        return address, port

    def _form_url(self) -> str:
        address, port = self._form_server()
        scheme = "https" if self.https_cb.isChecked() else "http"
        return f"{scheme}://{address}:{port}" if address else ""

    def _parse_form(self) -> Optional[dict]:
        """Validate + normalize the connection form. Returns a dict or None."""
        address, port = self._form_server()
        if not address:
            QMessageBox.warning(self, "Missing", "Enter a chassis address.")
            return None
        self.port_in.setValue(port)
        port = int(self.port_in.value())
        scheme = "https" if self.https_cb.isChecked() else "http"
        label = (self.label_in.text() or "").strip()
        auth = (self.auth_in.text() or "").strip()
        fault = server_login.fault_in(auth)
        if fault:
            QMessageBox.warning(self, "Auth token", fault)
            return None
        return {
            "url": f"{scheme}://{address}:{port}",
            "address": address,
            "port": port,
            "scheme": scheme,
            "label": label,
            "auth_token": auth,
        }

    def _queue(self, entry: dict) -> None:
        """Once per URL. The same one again fills in what the first one did
        not have, such as the token or the wish to connect."""
        for queued in self.chosen_connections:
            if queued.get("url") == entry["url"]:
                queued.update({k: v for k, v in entry.items() if v})
                return
        self.chosen_connections.append(entry)

    def _add_to_history_only(self) -> None:
        """Save form contents to history but don't add to tree or connect.
        Stays open so the operator can queue several."""
        entry = self._parse_form()
        if entry is None:
            return
        record_connection(
            entry["address"], entry["port"],
            label=entry["label"], scheme=entry["scheme"],
        )
        # Reload from disk so the table reflects the new entry
        self._entries = _load_history()
        self._populate_history_table()
        self.status_lbl.setText(
            f"Added {entry['address']}:{entry['port']} to history."
        )
        self._reset_form_for_next_entry()
        # Re-probe so the new entry gets a LED
        self._start_reachability_probe()

    def _add_to_tree_only(self) -> None:
        """Add to history + queue for the main TGen tree, no connect.

        Unlike _add_to_history_only, this records an entry in
        self.chosen_connections with connect_now=False — when the dialog
        closes, the parent's add_server_interface() will add these to
        the server_interfaces list with online=False. The periodic
        health worker still probes them; they flip online once
        /api/health responds. Stays open so several can be queued."""
        entry = self._parse_form()
        if entry is None:
            return
        entry["connect_now"] = False
        record_connection(
            entry["address"], entry["port"],
            label=entry["label"], scheme=entry["scheme"],
        )
        self._queue(entry)
        # Refresh history table too — chassis was added via record_connection
        self._entries = _load_history()
        self._populate_history_table()
        n = len(self.chosen_connections)
        self.status_lbl.setText(
            f"Queued {entry['address']}:{entry['port']} for TGen list "
            f"({n} chassis queued — Close to apply)."
        )
        self._reset_form_for_next_entry()
        self._start_reachability_probe()

    def _do_connect(self) -> None:
        """Form contents → history + tree + immediate connect. Closes."""
        entry = self._parse_form()
        if entry is None:
            return
        entry["connect_now"] = True
        record_connection(
            entry["address"], entry["port"],
            label=entry["label"], scheme=entry["scheme"],
        )
        # Append (not replace) — operator may have already queued
        # additions via "Add Without Connecting" before clicking Connect & Add.
        self._queue(entry)
        self._set_results(self.chosen_connections)
        self.accept()

    def _connect_selected_from_history(self) -> None:
        """Connect to every row currently selected in the history table. A
        token in the form goes to the row that the form shows."""
        rows = sorted(r.row() for r in self.table.selectionModel().selectedRows())
        if not rows:
            QMessageBox.warning(
                self, "No selection",
                "Select one or more rows in the table first."
            )
            return
        token = (self.auth_in.text() or "").strip()
        fault = server_login.fault_in(token)
        if fault:
            QMessageBox.warning(self, "Auth token", fault)
            return
        form = self._form_url()
        for i in rows:
            if 0 <= i < len(self._entries):
                e = self._entries[i]
                url = _entry_url(e)
                self._queue({
                    "url": url,
                    "address": e.get("address", ""),
                    "port": int(e.get("port", 5050)),
                    "scheme": e.get("scheme", "http"),
                    "label": e.get("label", ""),
                    "auth_token": token if url == form else "",
                    "connect_now": True,
                })
                record_connection(
                    e.get("address", ""), int(e.get("port", 5050)),
                    label=e.get("label", ""), scheme=e.get("scheme", "http"),
                )
        self._set_results(self.chosen_connections)
        self.accept()

    def _close_with_queued(self) -> None:
        """Close button — accepts if anything was queued via Add Without Connecting
        List (so the parent applies those tree-adds), else rejects.

        Differentiates the two close paths:
          • User clicked Add Without Connecting N times then Close → accept
            with chosen_connections holding N connect_now=False entries
          • User opened the dialog and clicked Close without queueing
            anything → reject (no-op for the parent)
        Either way, any Save to History rows are already persisted to
        chassis_history.json on disk.
        """
        if self.chosen_connections:
            self._set_results(self.chosen_connections)
            self.accept()
        else:
            self.reject()

    def _reset_form_for_next_entry(self) -> None:
        """Clear the connection form so the operator can type another
        chassis without accidentally re-submitting the same one."""
        self.address_in.clear()
        self.label_in.clear()
        self.auth_in.clear()
        self.address_in.setFocus()

    def _set_results(self, entries: list) -> None:
        """Populate result attributes from a list of parsed entries."""
        self.chosen_connections = list(entries)
        if entries:
            first = entries[0]
            self.chosen_url = first["url"]
            self.chosen_label = first.get("label", "")
            self.chosen_auth = first.get("auth_token", "")
            self.chosen_address = first.get("address", "")
            self.chosen_port = int(first.get("port", 5050))
            self.chosen_scheme = first.get("scheme", "http")

    # -- Cleanup -------------------------------------------------------------

    def closeEvent(self, e):
        if self._worker and self._worker.isRunning():
            self._worker.stop()     # it ends by itself
        super().closeEvent(e)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _entry_url(entry: dict) -> str:
    try:
        port = int(entry.get("port", 5050))
    except (TypeError, ValueError):
        port = 5050
    return f"{entry.get('scheme', 'http')}://{entry.get('address', '')}:{port}"


def _pretty_age(iso: str) -> str:
    """Turn an ISO timestamp into '2 min ago' / '3 days ago' / etc."""
    if not iso:
        return "—"
    try:
        then = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return iso[:19]
    delta = datetime.now() - then
    secs = int(delta.total_seconds())
    if secs < 60:
        return f"{secs}s ago"
    mins = secs // 60
    if mins < 60:
        return f"{mins} min ago"
    hours = mins // 60
    if hours < 24:
        return f"{hours}h ago"
    days = hours // 24
    if days < 30:
        return f"{days}d ago"
    months = days // 30
    if months < 12:
        return f"{months}mo ago"
    return f"{days // 365}y ago"
