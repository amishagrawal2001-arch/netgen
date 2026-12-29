"""DHCP-related functionality for DevicesTab."""

import copy
import ipaddress
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from typing import List, Dict, Optional, Any
from urllib.parse import quote

import requests
from PyQt5.QtCore import QEvent, QObject, Qt, QSize, QTimer
from PyQt5.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from utils.devices_tab_background import in_background, tell
from utils.local_time import local_time
from utils.qthread_keepalive import keep
from utils.server_errors import request_error_reason, response_reason
from utils.table_look import set_table_look
from utils.wide_form import WideForm


# v0.5.231 (audit U monitor-6): plain-English disambiguation for
# the DHCP state strings. Client-mode has 3 overlapping "off"
# strings (Stopped / No Lease / Requesting); server-mode has 3
# failure modes (No Pool / Server Down / Failed). Operators saw
# the same label for meaningfully different states — this helper
# gives the State column tooltip a one-line explanation for each.
_DHCP_STATE_HINTS_CLIENT = {
    "stopped":    "Client container is DOWN — start the device to bring dhclient up.",
    "no lease":   "dhclient is running but hasn't offered a lease yet — check the DHCP server is reachable.",
    "requesting": "dhclient is mid-DORA — solicited a DHCPOFFER and waiting for the ACK. Legitimate transient state.",
    "renewing":   "dhclient is inside the lease-time renewal window, talking to the server that first gave it the lease.",
    "rebinding":  "Renewal to the original server failed; dhclient is broadcasting to any DHCP server that will answer.",
    "leased":     "Client holds a valid DHCP lease — see the Lease IP / Gateway columns.",
    "failed":     "dhclient exited or refused to launch — check dhcp_last_error for the specific reason.",
}
_DHCP_STATE_HINTS_SERVER = {
    "server running": "dnsmasq is up and answering DHCP requests.",
    "server down":    "dnsmasq should be running but isn't (crashed or was killed) — monitor will attempt to restart with backoff.",
    "no pool":        "Server-mode device has no pool_start/pool_end attached — dnsmasq refuses to launch. Click 'Attach Pool' or Edit the device to set a pool range.",
    "failed":         "dnsmasq refused to launch for a reason OTHER than a missing pool — check dhcp_last_error for the specific cause.",
    "disabled":       "DHCP is not enabled on this device.",
}


def _state_hint_tooltip(state_str: str, mode: str) -> str:
    """Return a human-readable one-line explanation for a DHCP state
    label, keyed by the device's mode. Empty string when there's
    no hint (unknown state / mode). Used to decorate the State
    column tooltip so operators aren't left guessing what "No Lease"
    means vs "Stopped" vs "Requesting"."""
    key = str(state_str or "").strip().lower()
    if not key:
        return ""
    if mode == "server":
        return _DHCP_STATE_HINTS_SERVER.get(key, "")
    # Default to client-mode hints (also covers empty mode).
    return _DHCP_STATE_HINTS_CLIENT.get(key, "")


def move_dhcp_pools(config: Dict, moves) -> Dict:
    """The DHCP config for a further device of a batch: what lies in the
    network of the first device lies in the same place of this one's network.
    A pool for clients behind a relay lies elsewhere, and stays. `moves` has
    (address/mask of the first device, of this one) for IPv4 and IPv6."""
    config = copy.deepcopy(config)
    for first, own in moves:
        try:
            old, new = (ipaddress.ip_interface(address).network for address in (first, own))
        except ValueError:
            continue        # no address of this kind
        step = int(new.network_address) - int(old.network_address)

        def moved(found):
            address, slash, prefix = found[0].partition("/")
            try:
                network = ipaddress.ip_network(found[0], strict=False)
                if network.version == old.version and network.subnet_of(old):
                    return f"{ipaddress.ip_address(address) + step}{slash}{prefix}"
            except ValueError:
                pass        # some other word or number
            return found[0]

        def move(value):
            if isinstance(value, list):
                return [move(one) for one in value]
            return re.sub(r"[0-9A-Fa-f.:]+(/\d+)?", moved, value) if isinstance(value, str) else value

        config = {key: move(value) for key, value in config.items()}
    return config


class DHCPPoolDialog(QDialog):
    """Dialog to create or edit a DHCP pool definition."""

    def __init__(self, parent=None, defaults: Dict = None, is_edit: bool = False):
        super().__init__(parent)
        self.defaults = defaults or {}
        self.is_edit = is_edit
        self.setWindowTitle("Edit DHCP Pool" if is_edit else "Add DHCP Pool")
        self._build_ui()

    def _build_ui(self):
        # v0.5.353 (audit ui-cramp): Qt auto-size produced a ~700px
        # window that clipped the Relay Return-Hop placeholder
        # ("Optional. Relay's IP on the SERVER's segment (e.g.
        # 172.16.30.10).") and left every field cramped. Set a
        # roomier minimum so the longest placeholder fits and the
        # label column doesn't crowd the inputs.
        self.setMinimumWidth(960)

        layout = QVBoxLayout(self)

        form = WideForm()
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)

        self.pool_name_edit = QLineEdit(self.defaults.get("name", ""))
        self.pool_name_edit.setPlaceholderText("e.g. lab_pool_1")
        if self.is_edit:
            self.pool_name_edit.setReadOnly(True)
        form.addRow("Pool Name:", self.pool_name_edit)

        self.pool_start_edit = QLineEdit(self.defaults.get("pool_start", ""))
        self.pool_start_edit.setPlaceholderText("e.g. 192.168.50.10")
        form.addRow("Pool Start:", self.pool_start_edit)

        self.pool_end_edit = QLineEdit(self.defaults.get("pool_end", ""))
        self.pool_end_edit.setPlaceholderText("e.g. 192.168.50.200")
        form.addRow("Pool End:", self.pool_end_edit)

        self.gateway_edit = QLineEdit(self.defaults.get("gateway", ""))
        self.gateway_edit.setPlaceholderText("Router IP (optional)")
        form.addRow("Gateway:", self.gateway_edit)

        self.lease_time_spin = QSpinBox()
        self.lease_time_spin.setRange(0, 604800)
        self.lease_time_spin.setValue(int(self.defaults.get("lease_time", 0) or 0))
        self.lease_time_spin.setSpecialValueText("Default")
        self.lease_time_spin.setToolTip("Lease time in seconds (0 uses container default)")
        form.addRow("Lease Time (s):", self.lease_time_spin)

        self.gateway_route_edit = QLineEdit()
        existing_routes = self.defaults.get("gateway_routes") or self.defaults.get("gateway_route")
        if isinstance(existing_routes, (list, tuple)):
            self.gateway_route_edit.setText(", ".join(existing_routes))
        elif isinstance(existing_routes, str):
            self.gateway_route_edit.setText(existing_routes)
        self.gateway_route_edit.setPlaceholderText("Comma-separated CIDRs (optional)")
        form.addRow("Gateway Route(s):", self.gateway_route_edit)

        # v0.5.245 (audit U relay-mode): DHCP relay support. Leave
        # empty for direct-attached clients (server serves clients
        # on its own L2 segment — the historical default). Fill
        # with the RELAY's IP on the SERVER's segment when clients
        # are behind a DHCP relay (e.g. 172.16.30.10 = the switch's
        # irb.10 SVI when clients are on irb.30 = 192.168.30.1).
        # When set:
        #   • server skips anchoring `.1` in the pool subnet on its
        #     interface (would collide with the relay's IP)
        #   • pool subnet route installs as `<pool> via <relay_hop>`
        #     so OFFER packets to giaddr traverse back correctly
        self.relay_return_hop_edit = QLineEdit(
            self.defaults.get("relay_return_hop", "")
        )
        self.relay_return_hop_edit.setPlaceholderText(
            "Optional. Relay's IP on the SERVER's segment (e.g. 172.16.30.10)."
        )
        self.relay_return_hop_edit.setToolTip(
            "Only for clients behind a DHCP relay: the relay's address in the network "
            "of this server.\nThe answers go there. Leave it empty for clients in the "
            "same network."
        )
        form.addRow("Relay Return-Hop:", self.relay_return_hop_edit)

        # v0.5.231 (audit U client-7): named-pool IPv6 fields.
        # Pre-fix, DHCPPoolDialog was IPv4-only — IPv6 DHCP servers
        # could only be built via the Add Device inline block,
        # never as reusable named pools. All three IPv6 fields are
        # optional; a pool with only IPv4 stays IPv4-only.
        form.addRow(QLabel("<b>IPv6 (optional)</b>"))
        self.pool6_start_edit = QLineEdit(
            self.defaults.get("pool6_start") or self.defaults.get("ipv6_pool_start") or ""
        )
        self.pool6_start_edit.setPlaceholderText("e.g. 2001:db8:50::100")
        form.addRow("IPv6 Pool Start:", self.pool6_start_edit)

        self.pool6_end_edit = QLineEdit(
            self.defaults.get("pool6_end") or self.defaults.get("ipv6_pool_end") or ""
        )
        self.pool6_end_edit.setPlaceholderText("e.g. 2001:db8:50::1ff")
        form.addRow("IPv6 Pool End:", self.pool6_end_edit)

        self.prefix6_edit = QLineEdit(
            str(self.defaults.get("prefix6") or self.defaults.get("ipv6_prefix") or "")
        )
        self.prefix6_edit.setPlaceholderText("Prefix length (e.g. 64)")
        form.addRow("IPv6 Prefix:", self.prefix6_edit)

        self.description_edit = QLineEdit(self.defaults.get("description", ""))
        self.description_edit.setPlaceholderText("Friendly description (optional)")
        form.addRow("Description:", self.description_edit)

        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _validate(self) -> str:
        name = self.pool_name_edit.text().strip()
        if not name:
            return "Pool name is required."

        # v0.5.344 (audit dhcp-pool-v6-only-allowed): allow v6-only
        # pools. Pre-fix, v4 pool_start / pool_end were mandatory
        # even when the operator wanted a pure v6 pool — the
        # validator refused with "Pool start and end addresses are
        # required" before even inspecting the v6 fields. Operator
        # on srv06 2026-09-15 hit this creating a v6-only pool for
        # device5's relay-mode DHCPv6 server.
        #
        # New rule: require at LEAST ONE family (v4 or v6). The v4
        # block only validates when at least one of pool_start /
        # pool_end is filled (matching the "partial config is an
        # error" pattern the v6 block already uses).
        pool_start = self.pool_start_edit.text().strip()
        pool_end = self.pool_end_edit.text().strip()
        pool6_start_probe = self.pool6_start_edit.text().strip()
        pool6_end_probe = self.pool6_end_edit.text().strip()
        prefix6_probe = self.prefix6_edit.text().strip()
        _v4_any = bool(pool_start or pool_end)
        _v6_any = bool(pool6_start_probe or pool6_end_probe or prefix6_probe)
        if not _v4_any and not _v6_any:
            return (
                "Pool needs at least one address family — fill either "
                "the IPv4 (Pool Start + Pool End) or the IPv6 (Pool "
                "Start + Pool End + Prefix Length) fields, or both."
            )
        if _v4_any:
            if not (pool_start and pool_end):
                return (
                    "IPv4 pool needs BOTH Pool Start and Pool End. "
                    "Leave both blank for a v6-only pool."
                )
            try:
                start_ip = ipaddress.IPv4Address(pool_start)
                end_ip = ipaddress.IPv4Address(pool_end)
                if int(start_ip) > int(end_ip):
                    return "Pool start IP must be less than or equal to pool end IP."
            except ValueError as exc:
                return f"Invalid pool address: {exc}"

        # v0.5.230 (audit U client-8): validate the gateway address.
        # Pre-fix, arbitrary strings were accepted and saved to the
        # server → dnsmasq refused to launch later with an opaque
        # config error.
        gateway_val = self.gateway_edit.text().strip()
        if gateway_val:
            try:
                ipaddress.IPv4Address(gateway_val)
            except ValueError as exc:
                return f"Invalid gateway address '{gateway_val}': {exc}"

        # v0.5.231 (audit U client-7): validate the new optional
        # IPv6 pool fields (parity with IPv4 v0.5.229 checks).
        pool6_start = self.pool6_start_edit.text().strip()
        pool6_end = self.pool6_end_edit.text().strip()
        prefix6 = self.prefix6_edit.text().strip()
        if pool6_start or pool6_end or prefix6:
            # All three are required if any is set.
            if not (pool6_start and pool6_end and prefix6):
                return (
                    "IPv6 pool needs Pool Start, Pool End, AND Prefix "
                    "Length. Leave all three blank for an IPv4-only pool."
                )
            try:
                _s6 = ipaddress.IPv6Address(pool6_start)
                _e6 = ipaddress.IPv6Address(pool6_end)
                if int(_s6) > int(_e6):
                    return (
                        f"IPv6 Pool Start ({pool6_start}) must be ≤ "
                        f"Pool End ({pool6_end})."
                    )
            except ValueError as exc:
                return f"Invalid IPv6 pool address: {exc}"
            try:
                _p6 = int(prefix6)
                if _p6 < 0 or _p6 > 128:
                    return "IPv6 Prefix must be between 0 and 128."
            except ValueError:
                return f"IPv6 Prefix '{prefix6}' must be a positive integer."

        routes_text = self.gateway_route_edit.text().strip()
        if routes_text:
            for token in routes_text.replace(";", ",").split(","):
                route_val = token.strip()
                if not route_val:
                    continue
                try:
                    ipaddress.ip_network(route_val, strict=False)
                except ValueError as exc:
                    return f"Invalid gateway route '{route_val}': {exc}"
        return ""

    def accept(self):
        error_msg = self._validate()
        if error_msg:
            QMessageBox.warning(self, "Invalid Input", error_msg)
            return
        super().accept()

    def get_payload(self) -> Dict:
        routes = []
        routes_text = self.gateway_route_edit.text().strip()
        if routes_text:
            for token in routes_text.replace(";", ",").split(","):
                value = token.strip()
                if value:
                    routes.append(value)
        payload = {
            "name": self.pool_name_edit.text().strip(),
            "pool_start": self.pool_start_edit.text().strip(),
            "pool_end": self.pool_end_edit.text().strip(),
            "gateway": self.gateway_edit.text().strip(),
            "gateway_routes": routes,
            "description": self.description_edit.text().strip(),
            # v0.5.231 (audit U client-7): optional IPv6 fields. Sent
            # verbatim; empty strings mean "IPv4-only pool" and the
            # server persists them as empty. Named-pool consumers on
            # the server side that don't understand these keys will
            # ignore them safely.
            "pool6_start": self.pool6_start_edit.text().strip(),
            "pool6_end": self.pool6_end_edit.text().strip(),
            "prefix6": self.prefix6_edit.text().strip(),
            # v0.5.245 (audit U relay-mode): optional relay next-hop.
            # Empty = direct-attached pool (server serves clients on
            # its own segment). Set = server routes to the pool
            # subnet via this IP and skips anchoring `.1` on its
            # own interface. See the tooltip on the input for full
            # semantics.
            "relay_return_hop": self.relay_return_hop_edit.text().strip(),
        }
        lease_time = int(self.lease_time_spin.value())
        if lease_time > 0:
            payload["lease_time"] = lease_time
        else:
            payload["lease_time"] = None
        return payload


def _answer_of(response, *good):
    """The JSON of an answer. Raises, with the server's reason, when its status
    is none of `good` (200)."""
    if response.status_code not in (good or (200,)):
        raise ValueError(response_reason(response))
    return response.json()


class ManageDHCPPoolsDialog(QDialog):
    """Dialog to view, create, edit, and delete DHCP pool definitions."""

    def __init__(self, parent, server_url: str):
        super().__init__(parent)
        self.server_url = server_url
        self.pools: List[Dict] = []
        self.setWindowTitle("Manage DHCP Pools")
        self.resize(820, 520)
        self._build_ui()
        self.load_pools()

    def _build_ui(self):
        layout = QVBoxLayout(self)

        info_label = QLabel(
            "Define reusable DHCP pools that can be attached to devices.\n"
            "Each pool contains a start/end address range, optional gateway, and optional gateway routes."
        )
        info_label.setWordWrap(True)
        info_label.setStyleSheet("color: #555; background: #f3f3f3; padding: 6px; border-radius: 3px;")
        layout.addWidget(info_label)

        # v0.5.234: expose IPv6 pool columns. Pre-fix, the dialog
        # (DHCPPoolDialog) accepted IPv6 fields since v0.5.231 but
        # this list view didn't surface them at all — operators
        # couldn't see their own IPv6 pool definitions from Manage
        # DHCP Pools.
        self.table = QTableWidget(0, 12)
        self.table.setHorizontalHeaderLabels(
            [
                "Name",
                "Pool Start",
                "Pool End",
                "Gateway",
                "IPv6 Pool Start",
                "IPv6 Pool End",
                "IPv6 Prefix",
                "Gateway Routes",
                "Lease Time (s)",
                "Description",
                "Created",
                "Updated",
            ]
        )
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        for idx in range(1, 12):
            header.setSectionResizeMode(idx, QHeaderView.ResizeToContents)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.itemDoubleClicked.connect(self.edit_selected_pool)
        layout.addWidget(self.table)

        button_bar = QHBoxLayout()
        self.add_button = QPushButton("Add Pool")
        self.add_button.clicked.connect(lambda: self.add_pool())
        self.edit_button = QPushButton("Edit Pool")
        self.edit_button.clicked.connect(lambda: self.edit_selected_pool())
        self.delete_button = QPushButton("Delete Pool")
        self.delete_button.clicked.connect(self.delete_selected_pool)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.load_pools)
        button_bar.addWidget(self.add_button)
        button_bar.addWidget(self.edit_button)
        button_bar.addWidget(self.delete_button)
        button_bar.addStretch()
        button_bar.addWidget(self.refresh_button)
        layout.addLayout(button_bar)

        close_layout = QHBoxLayout()
        self.state_label = QLabel()         # what is going on with the server
        self.state_label.setWordWrap(True)
        close_layout.addWidget(self.state_label, 1)
        close_button = QPushButton("Close")
        close_button.clicked.connect(self.accept)
        close_layout.addWidget(close_button)
        layout.addLayout(close_layout)

    def _asking(self, text):
        """The server is asked: `text` says what, and nothing else can be asked
        until _asking("")."""
        self.state_label.setText(text)
        for button in (self.add_button, self.edit_button, self.delete_button, self.refresh_button):
            button.setEnabled(not text)

    def load_pools(self):
        """Load pools from the backend and populate the table."""
        def ask():
            answer = _answer_of(requests.get(f"{self.server_url}/api/dhcp/pools", timeout=10))
            return answer.get("pools", []) + self._fetch_device_default_pools()

        def answered(pools, error):
            self._asking("")
            if error is not None:
                self.state_label.setText(
                    f"The DHCP pools could not be fetched: {request_error_reason(error)}. "
                    "Click Refresh to try again.")
                return
            self.pools = pools
            self.populate_table()

        self._asking("Fetching the DHCP pools from the server…")
        in_background(self, ask, answered)

    def _change(self, doing, request, failed, again=None):
        """Create, change or delete a pool, then show what the server has now.
        When it fails, `again` opens the dialog with what was typed."""
        parent = self.parent()

        def answered(_answer, error):
            self._asking("")
            if error is None:
                self.load_pools()
                return
            QMessageBox.warning(self, failed, request_error_reason(error))
            if again is not None:
                again()

        def closed(_answer, error):
            if error is not None:
                tell(parent, f"{failed}: {request_error_reason(error)}")

        self._asking(doing)
        in_background(self, lambda: _answer_of(request(), 200, 201), answered, closed=closed)

    def _fetch_device_default_pools(self) -> List[Dict[str, Any]]:
        """Gather default DHCP pools derived from device configurations."""
        default_entries: List[Dict[str, Any]] = []
        try:
            resp = requests.get(f"{self.server_url}/api/device/database/devices", timeout=10)
            if resp.status_code != 200:
                return default_entries
            payload = resp.json()
            devices = payload.get("devices", [])
        except Exception as exc:
            logging.warning("[DHCP UI] Failed to fetch device defaults for pools: %s", exc)
            return default_entries

        for device in devices:
            dhcp_mode = (device.get("dhcp_mode") or "").lower()
            if dhcp_mode != "server":
                continue

            dhcp_config = device.get("dhcp_config") or {}
            if isinstance(dhcp_config, str):
                try:
                    dhcp_config = json.loads(dhcp_config) if dhcp_config else {}
                except Exception:
                    dhcp_config = {}
            if not isinstance(dhcp_config, dict):
                continue

            pool_start = dhcp_config.get("pool_start")
            pool_end = dhcp_config.get("pool_end")
            if not (pool_start and pool_end):
                continue

            device_name = device.get("device_name") or "Unnamed Device"
            pool_name = device_name
            gateway_value = dhcp_config.get("gateway") or device.get("ipv4_gateway") or ""
            gateway_routes = dhcp_config.get("gateway_route_normalized") or dhcp_config.get("gateway_route")
            if isinstance(gateway_routes, str):
                gateway_routes = [gateway_routes]
            elif not isinstance(gateway_routes, (list, tuple)):
                gateway_routes = []

            lease_time = dhcp_config.get("lease_time")
            if isinstance(lease_time, str) and lease_time.isdigit():
                lease_time_value = int(lease_time)
            else:
                lease_time_value = lease_time or ""

            default_entries.append(
                {
                    "name": pool_name,
                    "pool_start": pool_start,
                    "pool_end": pool_end,
                    "gateway": gateway_value,
                    "gateway_routes": gateway_routes,
                    "lease_time": lease_time_value,
                    "description": f"Default pool for device '{device_name}'",
                    "created_at": device.get("created_at") or "",
                    "updated_at": device.get("updated_at") or "",
                    "__source": "device-default",
                    "__device_id": device.get("device_id"),
                    "__device_name": device_name,
                }
            )
        return default_entries

    def populate_table(self):
        # v0.5.234: hide auto-generated device-default entries from
        # the shared catalog. Pre-fix, every device with pool_start /
        # pool_end in its dhcp_config had a "Default pool for device
        # '<name>'" entry synthesized into THIS list, mixing named-
        # pool definitions with per-device snapshots. Operators saw
        # a device's inconsistent auto-default (e.g. pool from an
        # earlier attach + gateway from the current template) and
        # thought Manage Pools was showing corrupt data. Device-
        # defaults are still visible per-device in the DHCP subtab's
        # Pools column — this list stays focused on reusable named
        # pools the operator explicitly created.
        self.table.setRowCount(0)
        for pool in self.pools:
            if pool.get("__source") == "device-default":
                continue
            row = self.table.rowCount()
            self.table.insertRow(row)
            display = [
                pool.get("name", ""),
                pool.get("pool_start", ""),
                pool.get("pool_end", ""),
                pool.get("gateway", "") or "",
                # v0.5.234: IPv6 columns — dialog has had these
                # since v0.5.231; list view was missing them.
                pool.get("pool6_start", "") or pool.get("ipv6_pool_start", "") or "",
                pool.get("pool6_end", "") or pool.get("ipv6_pool_end", "") or "",
                str(pool.get("prefix6") or pool.get("ipv6_prefix") or ""),
                ", ".join(pool.get("gateway_routes") or []),
                str(pool.get("lease_time") or ""),
                pool.get("description", "") or "",
                pool.get("created_at", "") or "",
                pool.get("updated_at", "") or "",
            ]
            for col, value in enumerate(display):
                item = QTableWidgetItem(value)
                item.setData(Qt.UserRole, pool)
                self.table.setItem(row, col, item)

    def _selected_pool(self) -> Optional[Dict]:
        selected = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        if not selected:
            return None
        row = selected[0].row()
        item = self.table.item(row, 2)
        if not item:
            return None
        return item.data(Qt.UserRole)

    def add_pool(self, defaults=None):
        dialog = DHCPPoolDialog(self, defaults=defaults or {})
        if dialog.exec_() != QDialog.Accepted:
            return
        payload = dialog.get_payload()
        self._change(
            f"Creating DHCP pool '{payload['name']}'…",
            lambda: requests.post(f"{self.server_url}/api/dhcp/pools", json=payload, timeout=10),
            "Create Failed", lambda: self.add_pool(payload))

    def edit_selected_pool(self, pool=None, typed=None):
        pool = pool or self._selected_pool()
        if not pool:
            QMessageBox.information(self, "Select Pool", "Select a DHCP pool to edit.")
            return
        if pool.get("__source") == "device-default":
            QMessageBox.information(
                self,
                "Read Only Pool",
                "Default pools come from device configurations.\n"
                "Edit the device's DHCP settings to change this range.",
            )
            return
        defaults = {
            "name": pool.get("name"),
            "pool_start": pool.get("pool_start"),
            "pool_end": pool.get("pool_end"),
            "gateway": pool.get("gateway") or "",
            "lease_time": pool.get("lease_time") or 0,
            "gateway_routes": pool.get("gateway_routes") or [],
            "description": pool.get("description") or "",
            # v0.5.344 (audit dhcp-pool-v6-only-allowed): preload the
            # v6 fields on edit so a pool created v6-only doesn't
            # lose them on save.
            "pool6_start": pool.get("pool6_start") or "",
            "pool6_end": pool.get("pool6_end") or "",
            "prefix6": pool.get("prefix6") or "",
            "relay_return_hop": pool.get("relay_return_hop") or "",
        }
        dialog = DHCPPoolDialog(self, defaults=typed or defaults, is_edit=True)
        if dialog.exec_() != QDialog.Accepted:
            return
        payload = dialog.get_payload()
        # Remove immutable fields / convert lease_time None
        update_payload = {
            "pool_start": payload["pool_start"],
            "pool_end": payload["pool_end"],
            "gateway": payload["gateway"],
            "gateway_routes": payload["gateway_routes"],
            "description": payload["description"],
            # v0.5.344: propagate v6 fields on update so operator's
            # edit doesn't drop the v6 half of a dual-stack pool.
            "pool6_start": payload.get("pool6_start", ""),
            "pool6_end": payload.get("pool6_end", ""),
            "prefix6": payload.get("prefix6", ""),
            "relay_return_hop": payload["relay_return_hop"],
        }
        if payload.get("lease_time"):
            update_payload["lease_time"] = payload["lease_time"]
        else:
            update_payload["lease_time"] = None
        url = f"{self.server_url}/api/dhcp/pools/{quote(pool.get('name') or '', safe='')}"
        self._change(
            f"Changing DHCP pool '{pool.get('name')}'…",
            lambda: requests.put(url, json=update_payload, timeout=10),
            "Update Failed", lambda: self.edit_selected_pool(pool, payload))

    def delete_selected_pool(self):
        pool = self._selected_pool()
        if not pool:
            QMessageBox.information(self, "Select Pool", "Select a DHCP pool to delete.")
            return
        if pool.get("__source") == "device-default":
            QMessageBox.information(
                self,
                "Read Only Pool",
                "Default pools attached to devices cannot be deleted here.\n"
                "Remove or edit the DHCP configuration from the device instead.",
            )
            return
        reply = QMessageBox.question(
            self,
            "Delete DHCP Pool",
            f"Are you sure you want to delete DHCP pool '{pool.get('name')}'?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        url = f"{self.server_url}/api/dhcp/pools/{quote(pool.get('name') or '', safe='')}"
        self._change(f"Deleting DHCP pool '{pool.get('name')}'…",
                     lambda: requests.delete(url, timeout=10), "Delete Failed")


def _attached_dhcp_pools(device_data):
    """{"primary": name or None, "additional": [names]} of a device record."""
    dhcp_config = device_data.get("dhcp_config") or {}
    if isinstance(dhcp_config, str):
        try:
            dhcp_config = json.loads(dhcp_config) if dhcp_config else {}
        except Exception:
            dhcp_config = {}
    if not isinstance(dhcp_config, dict):
        dhcp_config = {}

    existing_selection = {"primary": None, "additional": []}
    existing_pool_names = dhcp_config.get("pool_names")
    if isinstance(existing_pool_names, dict):
        existing_selection["primary"] = existing_pool_names.get("primary")
        additional = existing_pool_names.get("additional") or []
        if isinstance(additional, (list, tuple)):
            existing_selection["additional"] = [str(name) for name in additional if name]
    else:
        if dhcp_config.get("pool_name"):
            existing_selection["primary"] = dhcp_config.get("pool_name")
        additional = dhcp_config.get("additional_pools") or []
        if isinstance(additional, list):
            existing_selection["additional"] = [
                pool.get("pool_name")
                for pool in additional
                if isinstance(pool, dict) and pool.get("pool_name")
            ]
    return existing_selection


class AttachDHCPPoolsDialog(QDialog):
    """Dialog to attach one or more DHCP pools to a device."""

    def __init__(self, parent, server_url: str, device_name: str, device_id: str, device: Optional[Dict] = None):
        super().__init__(parent)
        self.server_url = server_url
        self.device_id = device_id
        self.device_name = device_name
        # v0.5.230 (audit U client-10): the parent now passes the
        # full device dict so we can pre-populate the gateway
        # override field with the current stored value.
        self.device = device or {}
        self.existing_selection = {"primary": None, "additional": []}
        self.pools: List[Dict] = []
        self.selection: Optional[Dict] = None
        self.primary_group = QButtonGroup(self)
        self.primary_group.setExclusive(True)
        self.setWindowTitle(f"Attach DHCP Pools - {device_name}")
        self.resize(900, 560)
        self._build_ui()
        self.load_pools()

    def _build_ui(self):
        layout = QVBoxLayout(self)

        info_label = QLabel(
            "Select one or more DHCP pools to attach to this device. "
            "Mark one pool as the primary range; additional pools are added as supplemental ranges."
        )
        info_label.setWordWrap(True)
        info_label.setStyleSheet("color: #555; background: #f7f7f7; padding: 6px; border-radius: 3px;")
        layout.addWidget(info_label)

        # v0.5.350 (audit attach-pool-dialog-v4-only): add v6 columns
        # so the operator can see + confidently attach v6-only or
        # dual-stack pools created via v0.5.344's Manage Pools. Pre-
        # fix, a v6-only pool showed Name + blank Pool Start/End/
        # Gateway cells — the operator couldn't tell what was in it
        # or if it was even a real pool. Column layout now:
        #   0 Primary | 1 Attach | 2 Name | 3 v4 Pool Start |
        #   4 v4 Pool End | 5 v4 Gateway | 6 v6 Pool Start |
        #   7 v6 Pool End | 8 v6 Prefix | 9 Gateway Routes |
        #   10 Lease | 11 Description
        self.table = QTableWidget(0, 12)
        self.table.setHorizontalHeaderLabels(
            [
                "Primary",
                "Attach",
                "Name",
                "IPv4 Pool Start",
                "IPv4 Pool End",
                "IPv4 Gateway",
                "IPv6 Pool Start",
                "IPv6 Pool End",
                "IPv6 Prefix",
                "Gateway Routes",
                "Lease",
                "Description",
            ]
        )
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        for idx in range(2, 12):
            header.setSectionResizeMode(idx, QHeaderView.ResizeToContents)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.NoSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        layout.addWidget(self.table)

        options_layout = QHBoxLayout()
        self.replace_checkbox = QCheckBox("Replace existing pools")
        self.replace_checkbox.setChecked(True)
        options_layout.addWidget(self.replace_checkbox)
        options_layout.addSpacing(20)
        options_layout.addWidget(QLabel("Gateway Override:"))
        self.gateway_override_edit = QLineEdit()
        # v0.5.230 (audit U client-10): pre-populate with the current
        # stored gateway (from dhcp_config.gateway) so the operator can
        # see + edit + BLANK it. Pre-fix, the field was always empty
        # and the get_payload path only sent the value when truthy —
        # meaning the operator could never CLEAR a previously-set
        # override. Now empty = explicit clear (see get_payload edit
        # below for the paired sender change).
        _current_gw = ""
        try:
            _current_gw = str(
                (self.device or {}).get("dhcp_config", {}).get("gateway") or ""
            )
        except Exception:
            _current_gw = ""
        self.gateway_override_edit.setText(_current_gw)
        self.gateway_override_edit.setPlaceholderText(
            "Blank = clear override; enter an IP to override the pool-defined gateway"
        )
        # v0.5.353 (audit ui-cramp): field previously pinned to 240px
        # even though the dialog itself is 900px wide — the 72-char
        # placeholder clipped mid-word. Widen so it fits and let the
        # dialog's layout absorb the extra room.
        self.gateway_override_edit.setMinimumWidth(500)
        options_layout.addWidget(self.gateway_override_edit)
        _clear_btn = QPushButton("Clear")
        _clear_btn.setToolTip("Clear the gateway override — device will use each pool's own gateway.")
        _clear_btn.clicked.connect(lambda: self.gateway_override_edit.setText(""))
        options_layout.addWidget(_clear_btn)
        options_layout.addStretch()
        layout.addLayout(options_layout)

        self.state_label = QLabel()         # what is going on with the server
        self.state_label.setWordWrap(True)
        layout.addWidget(self.state_label)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.ok_button = buttons.button(QDialogButtonBox.Ok)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def load_pools(self):
        """Fetch the pools there are, and the ones that this device has. Until
        then OK is off: without a pool in the table it would detach all."""
        def ask():
            device = _answer_of(requests.get(
                f"{self.server_url}/api/device/database/devices/{self.device_id}", timeout=5))
            pools = _answer_of(requests.get(f"{self.server_url}/api/dhcp/pools", timeout=10))
            return _attached_dhcp_pools(device), pools.get("pools", [])

        def answered(answer, error):
            if error is not None:
                self.state_label.setText(
                    f"The DHCP pools could not be fetched: {request_error_reason(error)}. "
                    "Close this window and open it again to try once more.")
                return
            self.existing_selection, self.pools = answer
            self.populate_table()
            self.ok_button.setEnabled(True)
            self.state_label.setText("" if self.pools else
                                     "There are no DHCP pools yet. Close this window and click "
                                     "'Manage Pools' to create one.")

        self.ok_button.setEnabled(False)
        self.state_label.setText("Fetching the DHCP pools from the server…")
        in_background(self, ask, answered)

    def populate_table(self):
        self.table.setRowCount(0)
        existing_primary = self.existing_selection.get("primary")
        existing_additional = set(self.existing_selection.get("additional") or [])
        for row, pool in enumerate(self.pools):
            self.table.insertRow(row)

            radio = QRadioButton()
            self.primary_group.addButton(radio, row)
            radio.toggled.connect(lambda checked, r=row: self._on_primary_toggled(r, checked))
            self.table.setCellWidget(row, 0, radio)

            checkbox = QCheckBox()
            checkbox.stateChanged.connect(lambda state, r=row: self._on_attach_toggled(r, state))
            self.table.setCellWidget(row, 1, checkbox)

            # v0.5.350: display v4 columns then v6 columns then
            # the shared metadata. Empty strings render as blank
            # cells (visually clear that this pool doesn't cover
            # that family). Pool6 fields come from v0.5.344's DB
            # migration + `_dhcp_pool_to_api` fields.
            display = [
                pool.get("name", ""),
                pool.get("pool_start", "") or "",
                pool.get("pool_end", "") or "",
                pool.get("gateway", "") or "",
                pool.get("pool6_start", "") or "",
                pool.get("pool6_end", "") or "",
                str(pool.get("prefix6", "") or ""),
                ", ".join(pool.get("gateway_routes") or []),
                str(pool.get("lease_time") or ""),
                pool.get("description", "") or "",
            ]
            for col, value in enumerate(display, start=2):
                item = QTableWidgetItem(value)
                item.setData(Qt.UserRole, pool)
                self.table.setItem(row, col, item)

            # Preselect existing assignments
            pool_name = pool.get("name")
            if pool_name == existing_primary:
                radio.setChecked(True)
                checkbox.setChecked(True)
            elif pool_name in existing_additional:
                checkbox.setChecked(True)
        # Ensure at least one primary is selected if possible
        if self.primary_group.checkedId() == -1 and self.table.rowCount() > 0:
            first_button = self.primary_group.button(0)
            if first_button:
                first_button.setChecked(True)
                checkbox = self.table.cellWidget(0, 1)
                if checkbox and not checkbox.isChecked():
                    checkbox.setChecked(True)

    def _on_primary_toggled(self, row: int, checked: bool):
        if checked:
            checkbox = self.table.cellWidget(row, 1)
            if checkbox and not checkbox.isChecked():
                checkbox.setChecked(True)

    def _on_attach_toggled(self, row: int, state: int):
        if state != Qt.Checked:
            button = self.primary_group.button(row)
            if button and button.isChecked():
                button.setChecked(False)

    def get_selection(self) -> Optional[Dict]:
        return self.selection

    def accept(self):
        selected_rows = []
        for row in range(self.table.rowCount()):
            checkbox = self.table.cellWidget(row, 1)
            if checkbox and checkbox.isChecked():
                selected_rows.append(row)

        # Allow detaching all pools if none are selected
        if not selected_rows:
            reply = QMessageBox.question(
                self,
                "Detach All Pools",
                "No pools are selected. This will detach all DHCP pools from this device.\n\nDo you want to continue?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return
            
            # Set selection to indicate detach all
            self.selection = {
                "primary_pool": None,
                "additional_pools": [],
                "replace_existing": True,
                "gateway_override": self.gateway_override_edit.text().strip(),
                "detach_all": True,
            }
            super().accept()
            return

        primary_row = self.primary_group.checkedId()
        if primary_row == -1 or primary_row not in selected_rows:
            primary_row = selected_rows[0]
            button = self.primary_group.button(primary_row)
            if button:
                button.setChecked(True)

        primary_pool = self.table.item(primary_row, 2).data(Qt.UserRole)
        additional = []
        for row in selected_rows:
            if row == primary_row:
                continue
            pool = self.table.item(row, 2).data(Qt.UserRole)
            additional.append(pool.get("name"))

        self.selection = {
            "primary_pool": primary_pool.get("name"),
            "additional_pools": [name for name in additional if name],
            "replace_existing": self.replace_checkbox.isChecked(),
            "gateway_override": self.gateway_override_edit.text().strip(),
            "detach_all": False,
        }
        super().accept()


class _WhenShown(QObject):
    """Calls ``then`` each time the widget comes into view."""

    def __init__(self, widget, then):
        super().__init__(widget)
        self._then = then
        widget.installEventFilter(self)

    def eventFilter(self, _widget, event):
        if event.type() == QEvent.Show:
            QTimer.singleShot(0, self._then)
        return False


class DHCPHandler:
    """Handler class for DHCP-focused UI interactions."""

    def __init__(self, parent_tab):
        self.parent = parent_tab
        self._dhcp_servers_asked = []
        self._dhcp_refresh_again = False
        self._dhcp_answers = {}         # {server: its devices}

    def setup_dhcp_subtab(self):
        """Initialise the DHCP subtabs with table and controls."""
        layout = QVBoxLayout(self.parent.dhcp_subtab)
        # Tight chrome — see BGP subtab for rationale.
        layout.setContentsMargins(2, 2, 2, 2)
        layout.setSpacing(2)

        headers = [
            "Device",
            "Interface",
            "VLAN",
            "Mode",
            "Pools",
            "State",
            "Lease IP",
            "Gateway",
            "Last Check",
        ]

        self.parent.dhcp_table = QTableWidget(0, len(headers))
        self.parent.dhcp_table.setWordWrap(False)  # else cut at a hyphen or a colon
        self.parent.dhcp_table.setHorizontalHeaderLabels(headers)
        self.parent.DHCP_COL = {h: i for i, h in enumerate(headers)}
        self.parent.dhcp_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.parent.dhcp_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.parent.dhcp_table.setSelectionMode(QTableWidget.SingleSelection)
        # v0.3.11: filter input ABOVE the table — parity with the
        # other sub-tabs.
        try:
            from utils.table_filter_bar import make_table_filter_row
            _dhcp_filter_row, self.parent._dhcp_filter_input = (
                make_table_filter_row(
                    table=self.parent.dhcp_table,
                    columns=(
                        "Device", "Interface", "VLAN", "Mode",
                        "Pools", "State", "Lease IP", "Gateway",
                    ),
                    placeholder=(
                        "Device / Interface / Pool / State / IP …"
                    ),
                    tooltip=(
                        "Substring filter — Device / Interface / VLAN / "
                        "Mode / Pool / State / IP. Case-insensitive."
                    ),
                )
            )
            self.parent.put_beside_tabs(self.parent.dhcp_subtab, _dhcp_filter_row)
        except Exception as _e:
            import logging as _lg
            _lg.warning(f"[DHCP TAB] filter row unavailable: {_e}")

        # Section header removed — tab name + table columns are enough.
        set_table_look(self.parent.dhcp_table)
        for name, width in (("Device", 140), ("Interface", 130), ("VLAN", 60), ("Mode", 80),
                            ("Pools", 280), ("State", 130), ("Lease IP", 180), ("Gateway", 130),
                            ("Last Check", 160)):
            self.parent.dhcp_table.setColumnWidth(self.parent.DHCP_COL[name], width)
        layout.addWidget(self.parent.dhcp_table)

        # v0.2.88: empty-state placeholder.
        try:
            from widgets.empty_state_overlay import EmptyStateOverlay
            self.parent.dhcp_empty_state = EmptyStateOverlay(
                self.parent.dhcp_table,
                "No DHCP servers or clients configured.\n\n"
                "Configure DHCP on a device via the main Devices "
                "table (right-click → Edit → enable DHCP). DHCP "
                "pools attached to running servers will appear "
                "here once Apply succeeds."
            )
        except Exception:
            pass  # overlay is advisory; never block sub-tab render

        # v0.2.95: Delete-key shortcut + right-click context menu.
        # Closes the cross-tab keyboard/mouse-RMB consistency sweep.
        # v0.5.218 (audit fix I): pre-fix the Delete-key shortcut
        # was `.connect(self.delete_selected_pool)` — but that
        # method only exists on ManageDHCPPoolsDialog, not on
        # DHCPHandler. The connect raised AttributeError at wiring
        # time, the outer bare `except Exception: pass` swallowed
        # it, and everything below (setContextMenuPolicy + the
        # customContextMenuRequested wire-up) never ran. Symptom:
        # Delete key did nothing on the DHCP subtab, right-click
        # showed no context menu. Fix: wire to a real handler on
        # DHCPHandler (`delete_selected_dhcp_row`, which detaches
        # all pools from the selected device — the sensible per-
        # row "delete" for a DHCP status table), point the menu
        # entry at the same method, and upgrade the outer except
        # to log at ERROR so a future missing-symbol regression
        # surfaces in the logs instead of silently disabling the
        # whole shortcut+menu block.
        try:
            from PyQt5.QtWidgets import QShortcut, QMenu
            from PyQt5.QtGui import QKeySequence
            from PyQt5.QtCore import Qt as _Qt
            _dhcp_del = QShortcut(
                QKeySequence(_Qt.Key_Delete), self.parent.dhcp_table,
            )
            _dhcp_del.setContext(_Qt.WidgetShortcut)
            _dhcp_del.activated.connect(self.delete_selected_dhcp_row)

            self.parent.dhcp_table.setContextMenuPolicy(_Qt.CustomContextMenu)
            def _on_dhcp_ctx(pos):
                menu = QMenu(self.parent.dhcp_table)
                act_refresh = menu.addAction("Refresh DHCP status")
                act_apply   = menu.addAction("Apply DHCP pools")
                menu.addSeparator()
                act_delete  = menu.addAction("Detach pools from selected device")
                act = menu.exec_(self.parent.dhcp_table.viewport().mapToGlobal(pos))
                if act is act_refresh:
                    try: self.refresh_dhcp_status()
                    except Exception as _rc_exc:
                        logging.error(f"[DHCP UI] context-menu Refresh failed: {_rc_exc}")
                elif act is act_apply:
                    try: self.apply_dhcp_pools()
                    except Exception as _ap_exc:
                        logging.error(f"[DHCP UI] context-menu Apply failed: {_ap_exc}")
                elif act is act_delete:
                    try: self.delete_selected_dhcp_row()
                    except Exception as _dl_exc:
                        logging.error(f"[DHCP UI] context-menu Detach failed: {_dl_exc}")
            self.parent.dhcp_table.customContextMenuRequested.connect(_on_dhcp_ctx)
        except Exception as _wire_exc:
            # v0.5.218: log at ERROR so a future missing-symbol wiring
            # regression is visible in logs (the whole shortcut+menu
            # block used to silently disappear). We still `pass`
            # afterwards to keep the app usable — losing keyboard
            # shortcuts on one subtab is not worth crashing over.
            logging.error(
                f"[DHCP UI] failed to wire Delete-key shortcut + context menu: "
                f"{_wire_exc}"
            )

        # DHCP action bar — unified chrome with Devices + BGP + OSPF
        # + ISIS + VXLAN.
        from PyQt5.QtWidgets import QFrame, QLabel
        action_bar = QFrame()
        action_bar.setStyleSheet(
            "QFrame { background-color: #f3f4f6; "
            "border-top: 1px solid #e5e7eb; border-radius: 0; }"
        )
        controls = QHBoxLayout(action_bar)
        controls.setAlignment(Qt.AlignLeft)
        controls.setSpacing(6)
        controls.setContentsMargins(6, 3, 6, 3)     # its buttons are 2 px higher

        BTN_BASE = (
            "QPushButton {"
            "  border: 1px solid #cbd5e1;"
            "  border-radius: 5px;"
            "  background-color: #ffffff;"
            "  padding: 0px;"
            "}"
            "QPushButton:hover { background-color: #f1f5f9; border-color: #94a3b8; }"
            "QPushButton:pressed { background-color: #e2e8f0; }"
            "QPushButton:disabled { background-color: #f9fafb; border-color: #e5e7eb; }"
        )
        BTN_APPLY = (
            "QPushButton {"
            "  border: 1px solid #2563eb;"
            "  border-radius: 5px;"
            "  background-color: #ffffff;"
            "  color: #1d4ed8;"
            "  padding: 0px;"
            "}"
            "QPushButton:hover { background-color: #eff6ff; border-color: #1d4ed8; }"
            "QPushButton:pressed { background-color: #dbeafe; }"
        )
        # v0.5.228: icon-ONLY buttons here were undiscoverable — operators
        # had no way to see what each 28x24 icon did without hovering, and
        # in practice they missed "Attach DHCP Pools" entirely. Now
        # icon + label, sized to fit the text.
        BTN_H, ICON_PX = 26, 14

        def load_icon(filename: str):
            from utils.qicon_loader import qicon
            return qicon("resources", f"icons/{filename}")

        def _dhcp_btn(icon_name, label, tooltip, style=BTN_BASE):
            b = QPushButton(label)
            b.setIcon(load_icon(icon_name))
            b.setIconSize(QSize(ICON_PX, ICON_PX))
            b.setMinimumHeight(BTN_H)
            b.setCursor(Qt.PointingHandCursor)
            b.setToolTip(tooltip)
            # Small horizontal padding so the icon doesn't kiss the text.
            padded = style.replace(
                "  padding: 0px;",
                "  padding: 2px 10px;",
            )
            b.setStyleSheet(padded)
            return b

        # Config group (left) — these are what turns "State: No Pool"
        # into a serving DHCP box. "Manage" defines named pools;
        # "Attach" hangs them off the selected server device.
        self.parent.dhcp_manage_button  = _dhcp_btn(
            "edit.png",  "Manage Pools",
            "Create, edit, or delete named DHCP pools (reusable across devices).",
        )
        self.parent.dhcp_attach_button  = _dhcp_btn(
            "readd.png", "Attach Pool",
            "Attach one or more named DHCP pools to the selected server device. "
            "Use this when the device shows State='No Pool'.",
        )

        # Runtime group (right)
        self.parent.dhcp_apply_button   = _dhcp_btn(
            "apply.png",   "Apply",
            "Apply attached DHCP pools on the selected server (writes dnsmasq config and restarts).",
            style=BTN_APPLY,
        )
        self.parent.dhcp_refresh_button = _dhcp_btn(
            "refresh.png", "Refresh",
            "Refresh DHCP status for all rows.",
        )

        # v0.5.231 (audit U client-11): rescue path — force-restart
        # dnsmasq / dhclient for a stuck device. Pre-fix, a device in
        # State=Failed / Server Down with a pool attached had no
        # client-side retry — only Refresh (read-only). The Restart
        # button POSTs /api/device/dhcp/restart which calls
        # ensure_dhcp_services with force_client_restart=True.
        self.parent.dhcp_restart_button = _dhcp_btn(
            "reload.png" if False else "refresh.png",  # icon fallback
            "Restart DHCP",
            "Force-restart dnsmasq (server-mode) or dhclient (client-"
            "mode) on the selected device. Use this to kick a stuck "
            "DHCP daemon without re-Applying the whole device config.",
            style=BTN_APPLY,
        )

        self.parent.dhcp_manage_button.clicked.connect(self.manage_dhcp_pools)
        self.parent.dhcp_attach_button.clicked.connect(self.attach_dhcp_pools)
        self.parent.dhcp_apply_button.clicked.connect(self.apply_dhcp_pools)
        # v0.5.250: user-clicked Refresh shows the modal progress
        # dialog; auto-triggered refreshes are silent.
        self.parent.dhcp_refresh_button.clicked.connect(
            lambda: self.refresh_dhcp_status(user_initiated=True)
        )
        self.parent.dhcp_restart_button.clicked.connect(self.restart_dhcp_service)

        for b in (self.parent.dhcp_manage_button, self.parent.dhcp_attach_button):
            controls.addWidget(b)

        sep = QLabel()
        sep.setFixedSize(1, BTN_H)
        sep.setStyleSheet("background-color: #cbd5e1; margin: 0 6px;")
        controls.addSpacing(4)
        controls.addWidget(sep)
        controls.addSpacing(4)

        for b in (
            self.parent.dhcp_apply_button,
            self.parent.dhcp_restart_button,
            self.parent.dhcp_refresh_button,
        ):
            controls.addWidget(b)

        controls.addStretch(1)
        layout.addWidget(action_bar)

        # Kick off an initial status refresh once the UI finishes rendering
        QTimer.singleShot(200, self.refresh_dhcp_status)
        # At that time no server is selected, and later nobody asked: the tab
        # was empty until Refresh was clicked.
        _WhenShown(self.parent.dhcp_subtab, self.refresh_dhcp_status)

    def refresh_dhcp_status(self, user_initiated: bool = False, check: bool = True):
        """Fetch DHCP status from server and update table.

        `check=False`: the server has just looked itself, see _on_sse_event.

        Kicks a server-side force-check first so the DB picks up live
        DHCP state (lease IP, mode, expiry) before the UI re-reads.
        Same pattern as the ARP / BGP / OSPF / ISIS refresh buttons.
        Failure of the force-check is non-fatal — we still render
        whatever is in the DB.

        v0.5.218 (audit fix J): the force-check + status fetch each
        do `requests` with 5-15s timeouts and were being called
        synchronously on the UI thread. On a slow / offline server
        every Refresh click froze the client for up to 20s.
        Wrapped in a QThread + indeterminate QProgressDialog.

        v0.5.250 (audit U refresh-stampede): two fixes to stop the
        "window frozen" symptom operators saw after any multi-device
        Apply:
          1. **Coalesce.** `refresh_dhcp_status` is called
             optimistically from many places (line 1117 startup;
             lines 1557/1695/1928 on Attach/Restart/Apply completion;
             the multi-device apply worker also fires one PER
             DEVICE via QTimer.singleShot). Without coalescing,
             every trigger stacked its own modal QProgressDialog +
             its own 15-20s HTTP worker. On a fresh Apply of 5
             devices you got 5 modal dialogs stacked back-to-back,
             each blocking the UI until it drained. Guard with
             `self._dhcp_refresh_in_flight` — a second call skips
             cleanly instead of stacking.
          2. **Silent auto-refresh.** Only the user-clicked Refresh
             button pops the modal. Auto-triggered refreshes
             (post-Apply/Attach/Restart) run silently in the
             background — same worker, just no progress dialog.
             That's the real fix for "polling freezes the window":
             those auto-refreshes were the polling.
        Refresh has no server-side side-effects → Cancel is
        enabled and safe (worker checks _should_stop between the
        force-check and the status GET). Worker keepalive on
        `self._dhcp_workers` mirrors the OSPF/BGP/ISIS SIGABRT
        guard against "QThread: Destroyed while thread is still
        running" on PyQt5 5.15.11 + Python 3.14.
        """
        server_urls = self.parent.get_server_urls()
        if not server_urls:
            logging.debug("[DHCP UI] No server URL configured")
            return

        # v0.5.250: coalesce — skip if a refresh is already in flight.
        if getattr(self, "_dhcp_refresh_in_flight", False):
            # Another selection, or a change, since then is asked when this one is done.
            self._dhcp_refresh_again |= not check or server_urls != self._dhcp_servers_asked
            logging.debug(
                "[DHCP UI] refresh already in flight — skipping this "
                "trigger (user_initiated=%s)", user_initiated,
            )
            return
        self._dhcp_refresh_in_flight = True
        self._dhcp_refresh_again = False
        self._dhcp_servers_asked = server_urls

        from PyQt5.QtCore import QThread, pyqtSignal
        from PyQt5.QtWidgets import QProgressDialog

        class RefreshDHCPWorker(QThread):
            # emits: ({server: its devices}, error_string) — error empty on OK.
            finished = pyqtSignal(dict, str)

            def __init__(self, urls):
                super().__init__()
                self.urls = urls
                self._should_stop = False

            def stop(self):
                self._should_stop = True

            def run(self):
                # At once: one that is away must not hold up the others.
                with ThreadPoolExecutor(max_workers=min(8, len(self.urls))) as pool:
                    answers = list(pool.map(self._ask, self.urls))
                if self._should_stop:
                    self.finished.emit({}, "cancelled")
                    return
                failed = [f"{url.split('://')[-1]}: {err}" if len(self.urls) > 1 else err
                          for url, (_devices, err) in zip(self.urls, answers) if err]
                self.finished.emit(
                    {url: devices for url, (devices, err) in zip(self.urls, answers) if not err},
                    "; ".join(failed))

            def _ask(self, url):
                """(devices, error) of one server."""
                # Step 1 — server-side force-check (non-fatal).
                try:
                    fc = requests.post(
                        f"{url}/api/dhcp/monitor/force-check",
                        timeout=15,
                    ) if check else None
                    if fc is None:
                        pass
                    elif fc.status_code == 200:
                        logging.info("[DHCP UI] force-check OK")
                    else:
                        logging.warning(
                            f"[DHCP UI] force-check returned HTTP {fc.status_code}"
                        )
                except Exception as fc_exc:
                    logging.warning(
                        f"[DHCP UI] force-check failed "
                        f"(will show cached state): {fc_exc}"
                    )

                if self._should_stop:
                    return [], "cancelled"

                # Step 2 — read (now-fresh) status from server.
                try:
                    response = requests.get(
                        f"{url}/api/device/dhcp/status", timeout=5,
                    )
                    if response.status_code != 200:
                        err = (
                            f"HTTP {response.status_code}: "
                            f"{response.text}"
                        )
                        logging.warning(
                            f"[DHCP UI] Failed to fetch status: {err}"
                        )
                        return [], err
                    return response.json().get("devices", []) or [], ""
                except Exception as exc:
                    logging.error(
                        f"[DHCP UI] Exception refreshing DHCP status: {exc}"
                    )
                    return [], str(exc)

        # v0.5.250: only pop the modal for a user-clicked Refresh.
        # Auto-triggered refreshes (post-Apply/Attach/Restart) run
        # silently — the modal was the primary "polling freezes the
        # window" symptom.
        progress = None
        if user_initiated:
            progress = QProgressDialog(
                "Refreshing DHCP status...", "Cancel", 0, 0, self.parent,
            )
            progress.setWindowModality(2)  # Qt.WindowModal
            progress.setMinimumDuration(0)
            progress.show()

        worker = RefreshDHCPWorker(server_urls)
        keep(worker)

        def _on_cancel():
            worker.stop()
            if progress is not None:
                progress.setLabelText(
                    "Cancelling — waiting for current request to finish..."
                )
        if progress is not None:
            progress.canceled.connect(_on_cancel)

        def _on_finished(answers, err):
            # v0.5.250: always drop the guard so the next trigger
            # can fire — even when the worker failed.
            self._dhcp_refresh_in_flight = False
            if self._dhcp_refresh_again:
                QTimer.singleShot(0, self.refresh_dhcp_status)
            if progress is not None:
                try:
                    progress.close()
                except Exception:
                    pass
            if err and err != "cancelled":
                # v0.5.230 (audit P client-12): pre-fix, refresh errors
                # were silently logged and the table stayed with stale
                # data — the operator had no way to know why the row
                # counts didn't update. Now surface a status-bar
                # message (non-modal, doesn't block workflow) so the
                # user sees the failure.
                try:
                    _msg = f"DHCP status refresh failed: {err}"
                    _sb = getattr(self.parent, "statusBar", None)
                    if callable(_sb):
                        _bar = _sb()
                        if _bar is not None:
                            _bar.showMessage(_msg, 5000)
                    elif hasattr(self.parent, "main_window"):
                        _mw = self.parent.main_window
                        if _mw is not None and hasattr(_mw, "statusBar"):
                            _bar = _mw.statusBar()
                            if _bar is not None:
                                _bar.showMessage(_msg, 5000)
                except Exception:
                    pass
            if err == "cancelled" or not answers:
                return
            # One that did not answer keeps its rows of before.
            self._dhcp_answers = {
                url: answers.get(url, self._dhcp_answers.get(url, []))
                for url in server_urls}
            devices = [dict(entry, asked_server=url)
                       for url, rows in self._dhcp_answers.items() for entry in rows]

            # v0.5.219 (audit fix C5): defer the table populate to
            # the next event-loop tick so it runs AFTER the QThread's
            # finished signal has fully unwound. Matches the deferred-
            # exec pattern applied to _run_dhcp_pool_post; keeps the
            # PyQt5 5.15.11 + Python 3.14 SIGABRT surface consistent
            # across all three v0.5.218-touched finish handlers
            # (Refresh, Attach, Apply).
            def _do_populate():
                try:
                    self._populate_dhcp_table(devices, server_urls[0])
                except Exception as exc:
                    logging.error(
                        f"[DHCP UI] Failed to populate DHCP table: {exc}"
                    )
            QTimer.singleShot(0, _do_populate)

        worker.finished.connect(_on_finished)
        worker.start()

        # SIGABRT guard — same pattern OSPF/BGP/ISIS/Ping use.
        if not hasattr(self, "_dhcp_workers"):
            self._dhcp_workers = []
        self._dhcp_workers.append(worker)

        def _still_running(w):
            try:
                return w.isRunning()
            except RuntimeError:
                return False
        self._dhcp_workers = [
            w for w in self._dhcp_workers if _still_running(w)
        ]

    def _populate_dhcp_table(self, rows: List[Dict], server_url: Optional[str] = None):
        """Populate the DHCP table. A row is of the server `server_url` when it
        does not say which one was asked for it."""
        table = self.parent.dhcp_table
        table.setRowCount(0)

        for entry in rows:
            row = table.rowCount()
            table.insertRow(row)
            self._set_item(row, "Device", entry.get("device_name", ""))
            self._set_item(row, "Interface", entry.get("interface") or entry.get("server_interface") or "")
            vlan_display = entry.get("vlan")
            if vlan_display is None:
                vlan_display = ""
            else:
                vlan_display = str(vlan_display)
            self._set_item(row, "VLAN", vlan_display)
            self._set_item(row, "Mode", (entry.get("mode") or "").title())
            self._set_item(row, "Pools", self._format_pool_names(entry))
            self._set_item(row, "State", entry.get("state", "Unknown"))
            # v0.5.222: when state is Failed, attach the server-side
            # error message as the State cell's tooltip so operators
            # see the actual dnsmasq stderr / config error on hover
            # instead of having to grep netgen-server logs.
            _last_err = (entry.get("last_error") or "").strip()
            # v0.5.231 (audit U monitor-6): three client-mode "off"
            # strings (Stopped, No Lease, Requesting) look the same
            # to operators — "why isn't this device leased?". Attach
            # a tooltip that disambiguates. Same for the two server-
            # mode failure modes (No Pool vs Server Down vs Failed).
            _state_str = str(entry.get("state") or "").strip()
            _tooltip_parts = []
            if _last_err:
                _tooltip_parts.append(_last_err)
            _mode = (entry.get("mode") or "").lower()
            _explain = _state_hint_tooltip(_state_str, _mode)
            if _explain:
                _tooltip_parts.append(_explain)
            if _tooltip_parts:
                try:
                    state_item = self.parent.dhcp_table.item(
                        row, self.parent.DHCP_COL["State"])
                    if state_item is not None:
                        state_item.setToolTip("\n\n".join(_tooltip_parts))
                except Exception:
                    pass
            # v0.5.229 (audit U client-13): the Lease IP + Gateway
            # columns previously ALWAYS read dhcp_lease_* fields —
            # correct for client-mode rows (dhclient wrote them),
            # meaningless for server-mode rows (the server device
            # HAS no lease from anyone else; dhcp_lease_* stays blank
            # or holds stale client-mode data from before the mode
            # flip). For server-mode rows, render the SERVED gateway
            # and its own interface IP instead. Then the operator can
            # read the columns at a glance: client rows show what the
            # dhclient obtained, server rows show what the device is
            # advertising to others.
            _mode = (entry.get("mode") or "").lower()
            if _mode == "server":
                # For server rows, "Lease IP" is meaningless; show
                # the server's own interface IPv4 (the address dnsmasq
                # is bound to). "Gateway" shows what the server hands
                # out to clients.
                _dhcp_cfg = entry.get("dhcp_config") or {}
                if isinstance(_dhcp_cfg, str):
                    try:
                        import json as _json
                        _dhcp_cfg = _json.loads(_dhcp_cfg) if _dhcp_cfg else {}
                    except Exception:
                        _dhcp_cfg = {}
                _server_ip = (
                    entry.get("server_interface_ip")
                    or _dhcp_cfg.get("server_ip")
                    or ""
                )
                _served_gw = _dhcp_cfg.get("gateway") or ""
                self._set_item(row, "Lease IP", _server_ip)
                self._set_item(row, "Gateway", _served_gw)
            else:
                # v0.5.342 (audit dhcpv6-lease-visibility-tab): mirror
                # v0.5.294's Devices-tab fallback into the DHCP tab.
                # For a DHCP-client whose v4 is empty (v6-only device
                # like operator's device6 on srv06), the Lease IP column
                # stayed blank even after the v6 lease landed —
                # `lease_ip` is v4-only. Fall back to `lease_ip6` +
                # `lease_prefix6` and mark with `(v6)` so a dual-stack
                # row still shows the v4 lease unambiguously. Same
                # pattern for Gateway → `lease_gateway6`.
                _v4_lease = entry.get("lease_ip") or ""
                _v6_lease = entry.get("lease_ip6") or ""
                _v6_prefix = entry.get("lease_prefix6") or ""
                if _v4_lease:
                    _lease_display = _v4_lease
                elif _v6_lease:
                    _lease_display = (
                        f"{_v6_lease}/{_v6_prefix} (v6)"
                        if _v6_prefix else f"{_v6_lease} (v6)"
                    )
                else:
                    _lease_display = ""
                self._set_item(row, "Lease IP", _lease_display)
                _v4_gw = entry.get("lease_gateway") or ""
                _v6_gw = entry.get("lease_gateway6") or ""
                if _v4_gw:
                    _gw_display = _v4_gw
                elif _v6_gw:
                    _gw_display = f"{_v6_gw} (v6)"
                else:
                    _gw_display = ""
                self._set_item(row, "Gateway", _gw_display)
            self._set_item(row, "Last Check", local_time(entry.get("last_check")))

            metadata = {
                "device_id": entry.get("device_id"),
                "mode": (entry.get("mode") or "").lower(),
                "entry": entry,
                # Another one can be selected later
                "server_url": entry.get("asked_server") or server_url,
            }
            for column_index in range(table.columnCount()):
                item = table.item(row, column_index)
                if item is not None:
                    item.setData(Qt.UserRole, metadata)

        # v0.3.11: reapply substring filter so it survives this rebuild.
        try:
            from utils.table_filter_bar import reapply_filter
            reapply_filter(getattr(self.parent, "_dhcp_filter_input", None))
        except Exception:
            pass

    def _format_pool_names(self, entry: Dict) -> str:
        """Human readable string for attached pool names or default pool."""
        pool_info = entry.get("pool_names") or {}
        if isinstance(pool_info, str):
            try:
                pool_info = json.loads(pool_info)
            except Exception:
                pool_info = {}
        if not isinstance(pool_info, dict):
            pool_info = {}

        primary = pool_info.get("primary")
        additional = pool_info.get("additional") or []
        display_parts: List[str] = []

        # Show named pools if available
        if primary:
            display_parts.append(f"{primary} (primary)")

        if isinstance(additional, (list, tuple, set)):
            for name in additional:
                if not name:
                    continue
                name_str = str(name)
                if name_str and name_str != primary:
                    display_parts.append(name_str)

        # If no named pools, show default pool (from Add Device dialog)
        if not display_parts:
            default_pool = entry.get("default_pool")
            if default_pool and isinstance(default_pool, dict):
                pool_range = default_pool.get("pool_range") or (
                    f"{default_pool.get('pool_start', '')}-{default_pool.get('pool_end', '')}"
                    if default_pool.get("pool_start") and default_pool.get("pool_end")
                    else ""
                )
                if pool_range:
                    display_parts.append(f"{pool_range} (default)")
                # v0.5.230 (audit U client-9): also render IPv6 pool.
                # Pre-fix, an IPv6-only server row's Pools column was
                # blank because only the IPv4 default_pool was checked.
                pool6_range = default_pool.get("pool6_range") or (
                    f"{default_pool.get('pool6_start', '')}-{default_pool.get('pool6_end', '')}"
                    if default_pool.get("pool6_start") and default_pool.get("pool6_end")
                    else ""
                )
                if pool6_range:
                    display_parts.append(f"{pool6_range} (v6 default)")

        return ", ".join(display_parts) if display_parts else ""

    def _set_item(self, row: int, column_name: str, value: str):
        """Set a table widget item ensuring alignment and tooltips."""
        col_index = self.parent.DHCP_COL[column_name]
        item = QTableWidgetItem(value if value is not None else "")
        item.setToolTip(value if value else "")
        item.setFlags(item.flags() & ~Qt.ItemIsEditable)
        if column_name in {"State", "Mode", "VLAN"}:
            item.setTextAlignment(Qt.AlignCenter)
        self.parent.dhcp_table.setItem(row, col_index, item)

    def _get_selected_metadata(self):
        selection_model = self.parent.dhcp_table.selectionModel()
        if not selection_model:
            return None
        selected_rows = selection_model.selectedRows()
        if not selected_rows:
            return None
        row_index = selected_rows[0].row()
        device_col = self.parent.DHCP_COL.get("Device")
        if device_col is None:
            return None
        item = self.parent.dhcp_table.item(row_index, device_col)
        if not item:
            return None
        metadata = item.data(Qt.UserRole)
        if not metadata:
            return None
        metadata = dict(metadata)
        metadata["row"] = row_index
        return metadata

    def delete_selected_dhcp_row(self):
        """Detach all DHCP pools from the device on the currently
        selected row.

        v0.5.218 (audit fix I): the Delete-key shortcut + context
        menu now route to this method. Pre-fix they pointed at
        `self.delete_selected_pool`, which only exists on the
        modal ManageDHCPPoolsDialog — the wire-up raised
        AttributeError and the whole shortcut+menu block silently
        disabled itself. For a device-oriented status table
        "Delete" naturally means "detach all pools from this
        device"; this is the same effect as opening Attach and
        confirming the detach-all prompt with no selection.
        """
        metadata = self._get_selected_metadata()
        if not metadata:
            QMessageBox.information(
                self.parent, "Select Device",
                "Select a DHCP row first.",
            )
            return

        mode = (metadata.get("mode") or "").lower()
        if mode != "server":
            QMessageBox.warning(
                self.parent, "Invalid Selection",
                "Only DHCP server rows have pools to detach.\n"
                "Client-mode devices manage their own leases.",
            )
            return

        server_url = metadata.get("server_url") or self.parent.get_server_url(silent=True)
        if not server_url:
            QMessageBox.warning(
                self.parent, "Server Unavailable",
                "No server is currently configured.",
            )
            return

        device_id = metadata.get("device_id")
        if not device_id:
            QMessageBox.warning(
                self.parent, "Error",
                "Unable to determine the selected device ID.",
            )
            return

        entry = metadata.get("entry", {}) or {}
        device_name = entry.get("device_name") or device_id
        reply = QMessageBox.question(
            self.parent, "Detach DHCP Pools",
            f"Detach all DHCP pools from '{device_name}'?\n\n"
            f"This will stop the DHCP server on that device.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        self._run_dhcp_pool_post(
            server_url=server_url,
            device_id=device_id,
            payload={"device_id": device_id, "detach_all": True},
            operation="attach",
            detach_all=True,
            device_name=device_name,
        )

    def manage_dhcp_pools(self):
        """Open the DHCP pool management dialog."""
        server_url = self.parent.get_server_url(silent=True)
        if not server_url:
            QMessageBox.warning(
                self.parent,
                "Server Not Configured",
                "Configure a server connection before managing DHCP pools.",
            )
            return

        dialog = ManageDHCPPoolsDialog(self.parent, server_url)
        # With several servers selected it is the first one: say which.
        from widgets.l2_emulation_tab import server_name
        dialog.setWindowTitle(f"{dialog.windowTitle()} – {server_name(self.parent.main_window, server_url)}")
        dialog.exec_()

    def restart_dhcp_service(self):
        """v0.5.231 (audit U client-11): rescue path — force-restart
        dnsmasq (server-mode) or dhclient (client-mode) on the
        selected device via POST /api/device/dhcp/restart.

        UX: no confirm prompt for the restart itself (the operator
        clicked the button); on completion, refresh the DHCP table
        so the new state / lease info shows up immediately.
        """
        metadata = self._get_selected_metadata()
        if not metadata:
            QMessageBox.information(
                self.parent, "Select Device",
                "Select a DHCP row first — Restart operates on the "
                "highlighted device.",
            )
            return
        device_id = metadata.get("device_id")
        if not device_id:
            QMessageBox.warning(
                self.parent, "Error",
                "Unable to determine the selected device ID.",
            )
            return
        server_url = metadata.get("server_url") or self.parent.get_server_url(silent=True)
        if not server_url:
            QMessageBox.warning(
                self.parent, "Server Unavailable",
                "No server is currently configured — connect first.",
            )
            return
        # v0.5.240 (audit U client-restart): timeout bumped 10 → 60
        # so the full server-side cycle fits: stop old daemon (≤5s),
        # sweep stray dhclients (~1s), start dhclient, wait up to
        # `lease_timeout` (default 20s) for the lease to appear.
        # Pre-fix, the operator saw "Read timed out" on every
        # Restart click even though the server-side restart WAS
        # in progress — the button felt dead.
        #
        # v0.5.374 (audit dhcp-restart-ui-freeze): move the
        # requests.post into a QThread worker so the UI stays
        # responsive during the 60 s worst-case wait. Pre-fix the
        # synchronous call on the main thread + `processEvents()`
        # gave the operator a frozen dialog with no cancel option
        # — clicking anywhere else in the client did nothing until
        # the request returned. Now: dedicated worker, cancel
        # button that terminates the worker (server side keeps
        # going but the UI unblocks), and result posted back via
        # signal to the main thread.
        from PyQt5.QtCore import QThread, pyqtSignal

        class RestartDHCPWorker(QThread):
            finished_ok = pyqtSignal(object)   # response
            finished_err = pyqtSignal(str)     # error msg

            def __init__(self, url, device_id):
                super().__init__()
                self._url = url
                self._device_id = device_id

            def run(self):
                try:
                    resp = requests.post(
                        self._url,
                        json={"device_id": self._device_id},
                        timeout=60,
                    )
                    self.finished_ok.emit(resp)
                except requests.RequestException as _exc:
                    self.finished_err.emit(str(_exc))

        _prog = QProgressDialog(
            "Restarting DHCP daemon on the selected device…\n"
            "(kill old dhclient/dnsmasq, spawn fresh, wait for lease)",
            "Cancel",  # v0.5.374: real Cancel button now — the
                       # worker stops on our side; the server-side
                       # cycle continues but we no longer freeze
                       # the operator's UI.
            0, 0, self.parent,
        )
        _prog.setWindowTitle("Restart DHCP")
        _prog.setWindowModality(Qt.WindowModal)
        _prog.setMinimumDuration(0)

        _worker = RestartDHCPWorker(
            f"{server_url}/api/device/dhcp/restart",
            device_id,
        )
        _result_box = {"resp": None, "err": None, "cancelled": False}

        def _on_ok(_r):
            _result_box["resp"] = _r
            _prog.close()

        def _on_err(_msg):
            _result_box["err"] = _msg
            _prog.close()

        def _on_cancel():
            # v0.5.374: user hit Cancel — flag it. QThread.quit()
            # signals event-loop exit; the actual requests.post
            # will continue on the socket until the 60 s timeout
            # or server response, but the UI is free again.
            _result_box["cancelled"] = True
            _prog.close()

        _worker.finished_ok.connect(_on_ok)
        _worker.finished_err.connect(_on_err)
        _prog.canceled.connect(_on_cancel)
        keep(_worker)       # after Cancel it still runs
        _worker.start()
        # Modal wait: exec_() blocks on THIS dialog only, so the
        # rest of the app remains responsive to events other than
        # this window. Cancel + finish both call _prog.close(),
        # which returns exec_ immediately.
        _prog.exec_()

        # Rebind for the classic linear flow below.
        if _result_box["cancelled"]:
            # Cancelled — no error surface, no state refresh.
            return
        if _result_box["err"] is not None:
            QMessageBox.warning(
                self.parent, "Restart Failed",
                f"Could not reach the server:\n{_result_box['err']}",
            )
            return
        resp = _result_box["resp"]
        if resp is None:
            # Should never happen (one branch always fires), but be safe.
            QMessageBox.warning(
                self.parent, "Restart Failed",
                "No response received from the server.",
            )
            return
        if resp.status_code != 200:
            # v0.5.244: unpack the structured error body. Server now
            # returns {error, family_errors: [...]} on hard failures.
            _err_body = ""
            _family_errs = []
            try:
                _js = resp.json() or {}
                _err_body = _js.get("error") or resp.text
                _family_errs = _js.get("family_errors") or []
            except Exception:
                _err_body = resp.text
            _detail = f"HTTP {resp.status_code}: {_err_body}"
            if _family_errs:
                _detail += "\n\nPer-family details:\n  " + "\n  ".join(_family_errs)
            QMessageBox.warning(
                self.parent, "Restart Failed", _detail,
            )
            return
        # Success — nudge the table to refresh so the operator sees
        # the new state (Server Running / Leased / etc.) right away.
        try:
            body = resp.json() or {}
        except Exception:
            body = {}
        # v0.5.244: honor "restarted_pending_lease" — dhclient restarted
        # OK but no lease landed within the timeout. Show a friendly
        # info dialog (not a scary Warning) so the operator knows the
        # restart itself worked; the monitor will pick up any late lease.
        _status = body.get("status") or ""
        _new_state = body.get("dhcp_state") or "(unknown)"
        if _status == "restarted_pending_lease":
            _warning = body.get("warning") or (
                "dhclient restarted but no lease yet. The DHCP monitor "
                "will keep polling."
            )
            _family_errs = body.get("family_errors") or []
            _extra = ""
            if _family_errs:
                _extra = "\n\nPer-family details:\n  " + "\n  ".join(_family_errs)
            QMessageBox.information(
                self.parent, "DHCP Restarted — Waiting for Lease",
                _warning + _extra,
            )
        else:
            try:
                _sb = getattr(self.parent, "statusBar", None)
                if callable(_sb):
                    _bar = _sb()
                    if _bar is not None:
                        _bar.showMessage(
                            f"DHCP restart succeeded — new state: {_new_state}",
                            4000,
                        )
            except Exception:
                pass
        # Kick a refresh so table + State column reflect reality.
        QTimer.singleShot(500, self.refresh_dhcp_status)

    def attach_dhcp_pools(self):
        """Attach DHCP pools from the shared catalog to the selected server."""
        metadata = self._get_selected_metadata()
        if not metadata:
            QMessageBox.information(self.parent, "Select Device", "Select a DHCP server row first.")
            return

        if (metadata.get("mode") or "") != "server":
            QMessageBox.warning(
                self.parent,
                "Invalid Selection",
                "Please select a DHCP server entry before attaching a pool.",
            )
            return

        server_url = metadata.get("server_url") or self.parent.get_server_url(silent=True)
        if not server_url:
            QMessageBox.warning(
                self.parent,
                "Server Unavailable",
                "No server is currently configured. Connect to a server before attaching DHCP pools.",
            )
            return

        device_id = metadata.get("device_id")
        if not device_id:
            QMessageBox.warning(self.parent, "Error", "Unable to determine the selected device ID.")
            return

        device_name = metadata.get("entry", {}).get("device_name") or "Selected Device"
        attach_dialog = AttachDHCPPoolsDialog(
            self.parent,
            server_url,
            device_name,
            device_id,
            # v0.5.230 (audit U client-10): pass the full device entry
            # so the Gateway Override field can pre-populate with the
            # currently-stored override value.
            device=metadata.get("entry"),
        )
        if attach_dialog.exec_() != QDialog.Accepted:
            return

        selection = attach_dialog.get_selection()
        if not selection:
            return

        # Handle detach all pools case
        if selection.get("detach_all"):
            payload = {
                "device_id": device_id,
                "detach_all": True,
            }
        else:
            payload = {
                "device_id": device_id,
                "primary_pool": selection["primary_pool"],
                "additional_pools": selection["additional_pools"],
                "replace_existing": selection["replace_existing"],
            }
            if selection.get("gateway_override"):
                payload["gateway"] = selection["gateway_override"]

        # v0.5.218 (audit fix J): wrap the attach POST (up to 20s
        # per click) in a QThread + indeterminate QProgressDialog.
        # Attach mutates server-side dnsmasq state, so Cancel is
        # DISABLED — matches OSPF/BGP/ISIS Apply policy against
        # interrupting partial applies. Results surface through
        # MultiDeviceResultsDialog on completion.
        self._run_dhcp_pool_post(
            server_url=server_url,
            device_id=device_id,
            payload=payload,
            operation="attach",
            detach_all=bool(selection.get("detach_all")),
            device_name=device_name,
        )

    def _run_dhcp_pool_post(self, server_url, device_id, payload,
                            operation, detach_all=False, device_name=None):
        """Common worker-driven POST for attach_dhcp_pools and
        apply_dhcp_pools.

        v0.5.218 (audit fix J): the pre-fix code did
        `requests.post(..., timeout=20)` on the UI thread. On a
        slow / partially-hung server the whole client froze for
        up to 20s per click. Cancel is disabled (matches OSPF/
        BGP/ISIS Apply); a keepalive on `self._dhcp_workers`
        guards against PyQt5 5.15.11 + Python 3.14 SIGABRT on
        premature QThread GC.
        """
        from PyQt5.QtCore import QThread, pyqtSignal
        from PyQt5.QtWidgets import QProgressDialog
        device_name = device_name or device_id

        class DHCPPoolPostWorker(QThread):
            # emits: (ok, http_status, error_message, results_json_or_none)
            finished = pyqtSignal(bool, int, str, object)

            def __init__(self, url, body):
                super().__init__()
                self.url = url
                self.body = body

            def run(self):
                try:
                    response = requests.post(
                        f"{self.url}/api/device/dhcp/server/attach_pools",
                        json=self.body, timeout=20,
                    )
                except requests.RequestException as exc:
                    self.finished.emit(False, 0, str(exc), None)
                    return
                if response.status_code != 200:
                    err = response.text
                    try:
                        err = response.json().get("error", err)
                    except ValueError:
                        pass
                    self.finished.emit(
                        False, response.status_code, err or "", None,
                    )
                    return
                try:
                    data = response.json()
                except ValueError:
                    data = None
                self.finished.emit(True, 200, "", data)

        if operation == "attach":
            if detach_all:
                label = "Detaching DHCP pools..."
            else:
                label = "Attaching DHCP pools..."
        else:
            label = "Applying DHCP pools..."

        # Indeterminate; Cancel disabled — same policy as OSPF/BGP/
        # ISIS Apply (interrupting a partial pool apply leaves
        # dnsmasq in a half-configured state).
        progress = QProgressDialog(label, "Cancel", 0, 0, self.parent)
        progress.setWindowModality(2)  # Qt.WindowModal
        progress.setCancelButton(None)
        progress.setMinimumDuration(0)
        progress.show()

        worker = DHCPPoolPostWorker(server_url, payload)
        keep(worker)

        def _on_finished(ok, http_status, err, data):
            try:
                progress.close()
            except Exception:
                pass

            # v0.5.219 (audit fix C5): defer any modal dialog exec_()
            # to the next event-loop iteration via QTimer.singleShot.
            # Pre-fix, the modal ran inline while the QThread's
            # finished signal was still unwinding — under PyQt5
            # 5.15.11 + Python 3.14 this ordering has bitten the
            # codebase enough to require SIGABRT guards elsewhere
            # (see the _dhcp_workers keepalive above, and the same
            # deferred-exec pattern already used in OSPF/BGP/ISIS
            # apply finish handlers).
            def _show_modal(dlg_title, dlg_msg, entries, level, do_refresh):
                try:
                    from widgets.devices_tab import MultiDeviceResultsDialog
                    MultiDeviceResultsDialog(
                        dlg_title, dlg_msg, entries, self.parent,
                    ).exec_()
                except Exception:
                    if level == "warning":
                        QMessageBox.warning(self.parent, dlg_title, dlg_msg)
                    else:
                        QMessageBox.information(self.parent, dlg_title, dlg_msg)
                if do_refresh:
                    try:
                        self.refresh_dhcp_status()
                    except Exception:
                        pass
                    if operation == "apply":
                        try:
                            from widgets.preflight_bar import kick_refresh
                            kick_refresh(self.parent)
                        except Exception:
                            pass

            if not ok:
                if operation == "attach":
                    title = ("DHCP Detach Failed" if detach_all
                             else "DHCP Pool Update Failed")
                    default_msg = (
                        "Failed to detach DHCP pools." if detach_all
                        else "Failed to update DHCP server pools."
                    )
                else:
                    title = "DHCP Apply Failed"
                    default_msg = "Failed to apply DHCP server pools."
                fail_msg = err or default_msg
                QTimer.singleShot(0, lambda t=title, m=fail_msg: _show_modal(
                    t,
                    f"{operation.title()} failed for device {device_name}",
                    [f"❌ {device_name}: {m}"],
                    "warning",
                    False,
                ))
                return

            # Success — success dialog + refresh (deferred).
            if operation == "attach":
                if detach_all:
                    title = "DHCP Pools Detached"
                    msg = "All DHCP pools detached from the server."
                else:
                    title = "DHCP Pools Attached"
                    msg = "The selected DHCP pools have been attached."
            else:
                title = "DHCP Pools Applied"
                msg = "Attached DHCP pools have been applied to the server."
            QTimer.singleShot(0, lambda t=title, m=msg: _show_modal(
                t, m, [f"✅ {device_name}: {m}"], "info", True,
            ))

        worker.finished.connect(_on_finished)
        worker.start()

        if not hasattr(self, "_dhcp_workers"):
            self._dhcp_workers = []
        self._dhcp_workers.append(worker)

        def _still_running(w):
            try:
                return w.isRunning()
            except RuntimeError:
                return False
        self._dhcp_workers = [
            w for w in self._dhcp_workers if _still_running(w)
        ]

    def apply_dhcp_pools(self):
        """Reapply the currently attached DHCP pools for the selected server."""
        metadata = self._get_selected_metadata()
        if not metadata:
            QMessageBox.information(self.parent, "Select Device", "Select a DHCP server row first.")
            return

        if (metadata.get("mode") or "") != "server":
            QMessageBox.warning(
                self.parent,
                "Invalid Selection",
                "Please select a DHCP server entry before applying pools.",
            )
            return

        server_url = metadata.get("server_url") or self.parent.get_server_url(silent=True)
        if not server_url:
            QMessageBox.warning(
                self.parent,
                "Server Unavailable",
                "No server is currently configured. Connect to a server before applying DHCP pools.",
            )
            return

        device_id = metadata.get("device_id")
        if not device_id:
            QMessageBox.warning(self.parent, "Error", "Unable to determine the selected device ID.")
            return

        button = self.parent.dhcp_apply_button
        if not button.isEnabled():
            return                  # the one before still asks for the device
        device_name = metadata.get("entry", {}).get("device_name") or device_id

        def answered(device_data, error):
            button.setEnabled(True)
            if error is not None:
                QMessageBox.warning(
                    self.parent, "DHCP Apply Failed",
                    f"The DHCP pools of '{device_name}' could not be read from the server: "
                    f"{request_error_reason(error)}")
                return
            self._apply_pools_of(device_data, server_url, device_id, device_name)

        button.setEnabled(False)
        in_background(
            self.parent,
            lambda: _answer_of(requests.get(
                f"{server_url}/api/device/database/devices/{device_id}", timeout=5)),
            answered, doing=f"Reading the DHCP pools of {device_name}…")

    def _apply_pools_of(self, device_data, server_url, device_id, device_name):
        """Send the pools that `device_data`, the server's record, has."""
        dhcp_config = device_data.get("dhcp_config") or {}
        if isinstance(dhcp_config, str):
            try:
                dhcp_config = json.loads(dhcp_config) if dhcp_config else {}
            except Exception:
                dhcp_config = {}
        if not isinstance(dhcp_config, dict):
            dhcp_config = {}

        pool_names = dhcp_config.get("pool_names") or {}
        if isinstance(pool_names, str):
            try:
                pool_names = json.loads(pool_names) if pool_names else {}
            except Exception:
                pool_names = {}
        if not isinstance(pool_names, dict):
            pool_names = {}

        primary_pool = pool_names.get("primary") or dhcp_config.get("pool_name")
        additional_pools = pool_names.get("additional") or []
        if isinstance(additional_pools, str):
            additional_pools = [additional_pools]
        if not isinstance(additional_pools, (list, tuple, set)):
            additional_pools = []

        # v0.5.218 (audit fix J): the two POST tails below used to
        # each block the UI thread on requests.post(..., timeout=20).
        # Route both through the shared _run_dhcp_pool_post worker
        # (indeterminate progress dialog, Cancel disabled to match
        # OSPF/BGP/ISIS Apply policy). preflight_bar.kick_refresh
        # (v0.2.85) is now handled by the worker's finished handler
        # for the "apply" operation.

        # Handle case where no pools are attached — ensure DHCP
        # server is stopped by sending detach_all.
        if not primary_pool:
            payload = {
                "device_id": device_id,
                "detach_all": True,
            }
            self._run_dhcp_pool_post(
                server_url=server_url,
                device_id=device_id,
                payload=payload,
                operation="apply",
                detach_all=True,
                device_name=device_name,
            )
            return

        payload = {
            "device_id": device_id,
            "primary_pool": primary_pool,
            "additional_pools": [
                str(name)
                for name in additional_pools
                if name and str(name) != primary_pool
            ],
            "replace_existing": True,
        }

        gateway_value = dhcp_config.get("gateway")
        if gateway_value:
            payload["gateway"] = gateway_value

        self._run_dhcp_pool_post(
            server_url=server_url,
            device_id=device_id,
            payload=payload,
            operation="apply",
            detach_all=False,
            device_name=device_name,
        )

