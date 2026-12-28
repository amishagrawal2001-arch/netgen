"""L2 Emulation tab — GUI surface for the L2 / multicast frame generators.

Mirrors what the CLI gets via `netgen-cli l2 start-*`: pick a protocol,
fill in a small form, click Start. A live session table below shows
every running emitter with its counter — frames sent, bytes sent, last
error, uptime.

Protocols today:
  * LACP (802.1AX)
  * LLDP (802.1AB)
  * VRRP v2 / v3 (RFC 3768 / 5798)
  * IGMP v2 / v3 (RFC 2236 / 3376)
  * PIM Hello (RFC 7761 §4.3)
  * BFD (RFC 5880)

One start can take several ports. The table also shows the devices that
the server hears on its ports: next to the emulation they answer, or in
a row of their own.

Backend: `server/l2_routes.py` → `utils/l2_protocols.py` (sending) and
`utils/l2_peers.py` (hearing). The tab is a thin REST client — no scapy
import here, no business logic.
"""

from __future__ import annotations

import html
import logging
import os
import time
from typing import Any, Dict, List, Optional

import requests

from PyQt5.QtCore import (
    QEvent, QObject, QSize, Qt, QTimer, QThread, pyqtSignal)
from PyQt5.QtGui import QColor, QFont, QKeySequence
from PyQt5.QtWidgets import (
    QAbstractItemView, QAbstractSpinBox, QApplication, QCheckBox, QComboBox, QDialog,
    QDialogButtonBox, QDoubleSpinBox, QFormLayout, QFrame, QGridLayout,
    QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMenu,
    QMessageBox, QPushButton, QScrollArea, QSizePolicy, QSpinBox,
    QTableWidget, QTableWidgetItem, QTextBrowser,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from utils.table_look import add_line, set_table_look
from utils.wide_form import WideForm
from widgets.empty_state_overlay import EmptyStateOverlay


logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────── input validators (v0.2.81)
# Lift the "validate before submitting" guard out of the per-protocol
# branches in _on_accept so all six protocols get the same checks. Until
# now, a typo'd MAC ("00:11:22:33:44:ZZ") or junk IP ("192.168.1.999")
# slipped through to scapy and surfaced as opaque "invalid MAC" errors
# in the sessions table's Last Error column. These return None if OK
# or a human-readable reason string the caller wraps in QMessageBox.

import ipaddress as _ipaddress
import re as _re

_MAC_RE = _re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")


def _validate_mac(value: str) -> Optional[str]:
    """Return None if ``value`` looks like a 6-byte MAC ``XX:XX:XX:XX:XX:XX``,
    or a short error string. Accepts uppercase and lowercase hex; rejects
    dash-separated and bare-hex forms (those are valid syntactically but
    the rest of the codebase expects colons)."""
    if not value:
        return "MAC address is empty"
    if not _MAC_RE.match(value.strip()):
        return (f"'{value}' isn't a valid MAC address — use "
                f"XX:XX:XX:XX:XX:XX (colon-separated hex bytes).")
    return None


def _validate_ip(value: str, *, family: str = "any") -> Optional[str]:
    """Return None if ``value`` parses as an IP address of the requested
    family (``"v4"`` / ``"v6"`` / ``"any"``), or a short error string.

    For VRRP virtual_ips we accept v4 only on version=2 and v4-or-v6 on
    version=3 — the caller picks the family.
    """
    if not value:
        return "IP address is empty"
    try:
        addr = _ipaddress.ip_address(value.strip())
    except (ValueError, TypeError):
        return (f"'{value}' isn't a valid IP address — must be IPv4 "
                f"(dotted quad) or IPv6.")
    if family == "v4" and not isinstance(addr, _ipaddress.IPv4Address):
        return f"'{value}' is IPv6; IPv4 required here."
    if family == "v6" and not isinstance(addr, _ipaddress.IPv6Address):
        return f"'{value}' is IPv4; IPv6 required here."
    return None


# ------------------------------------- shared with the other server tabs


def chosen_server(window) -> Optional[str]:
    """The server that the user has chosen; the only one needs no choice."""
    try:
        devices = getattr(window, "devices_tab", None)
        if devices and hasattr(devices, "get_server_url"):
            url = devices.get_server_url(silent=True)
            servers = getattr(window, "server_interfaces", None) or []
            if not url and len(servers) == 1:
                url = servers[0].get("address")
            return url
    except Exception:
        pass
    return os.environ.get(
        "NETGEN_SERVER_URL", "http://localhost:5050").rstrip("/")


def no_server_text(window) -> str:
    """What to do when no server is chosen."""
    if getattr(window, "server_interfaces", None):
        return "Choose a server on the left."
    return "There is no server yet. Add one: Server → Add TGEN Chassis…"


def server_entry(window, url: str) -> Dict[str, Any]:
    for s in getattr(window, "server_interfaces", None) or []:
        if str(s.get("address", "")).rstrip("/") == url.rstrip("/"):
            return s
    return {}


def server_name(window, url: str) -> str:
    """What the user knows a server by: "TG 0 · 192.0.2.10"."""
    host = _re.sub(r"^https?://|:\d+/?$|/$", "", url)
    tg = server_entry(window, url).get("tg_id")
    return f"TG {tg} · {host}" if tg is not None else host


def fetch_problem(http_code: int) -> str:
    """Why a server's answer is missing, in short."""
    if not http_code:
        return "The server does not answer."
    if http_code == 200:
        return "The server's answer can't be read."
    return f"The server answered with an error (HTTP {http_code})."


def show_no_answer(chip: QLabel, http_code: int) -> None:
    """The count of a table whose last fetch failed: its rows are old."""
    chip.setText("not known" if http_code else "no answer")
    chip.setStyleSheet(
        "background: #e2e8f0; color: #475569; font-size: 11px; "
        "padding: 2px 10px; border-radius: 9px;")
    chip.setToolTip("The table shows what was known before.")


def start_problem(msg: str, http_code: int) -> str:
    """Why a start failed."""
    if http_code:
        return f"HTTP {http_code}: {msg}"
    if msg.startswith("ReadTimeout"):
        return ("The server did not answer in time. It may have started all "
                "the same: look at the table first.")
    return fetch_problem(0)


def ask_again(parent, why: str) -> bool:
    """Say why a start failed. True if the user wants to change the settings
    and send them again."""
    return QMessageBox.question(
        parent, "Start failed", f"{why}\n\nChange the settings and try again?",
        QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes) == QMessageBox.Yes


class StatusLine(QLabel):
    """One line of text that takes the room it needs, but never makes the
    window wider: what does not fit ends with "…" and is shown on hover."""

    _full = ""

    def setText(self, text: str, more: str = "") -> None:
        """`more`: what to show on hover below the text itself."""
        self._full = text
        self.setToolTip(f"{text}\n{more}" if more else text)
        self._cut()
        self.updateGeometry()

    def text(self) -> str:
        return self._full

    def _cut(self) -> None:
        super().setText(self.fontMetrics().elidedText(
            self._full, Qt.ElideRight, self.contentsRect().width()))

    def minimumSizeHint(self):
        return QSize(0, super().minimumSizeHint().height())

    def sizeHint(self):
        border = self.width() - self.contentsRect().width()
        return QSize(
            self.fontMetrics().horizontalAdvance(self._full) + border + 2,
            self.minimumSizeHint().height())

    def event(self, event):
        done = super().event(event)
        if event.type() in (QEvent.Resize, QEvent.Show, QEvent.FontChange):
            self._cut()
        return done


class FilterOverlay(EmptyStateOverlay):
    """The empty table's text, and a word when the filter hides every row."""

    def __init__(self, table: QTableWidget, message: str):
        self._message = message
        super().__init__(table, message)

    def set_message(self, message: str) -> None:
        self._message = message
        self._refresh()

    def _refresh(self, *_args) -> None:
        try:
            rows = self._table.rowCount()
            hidden = rows > 0 and all(
                self._table.isRowHidden(row) for row in range(rows))
            self._label.setText("No row matches the filter." if hidden
                                else self._message)
            self._label.setVisible(hidden or not rows)
            self._reposition()
        except RuntimeError:
            return              # the table is gone


# ---------------------------------------------------------------- fetch worker


class _JsonFetchWorker(QThread):
    """Same pattern as topology_tab's worker — keeps the GUI thread
    alive while /api/l2/sessions resolves.

    Emits `failed(short_msg, http_code)` so the consumer can react
    differently to 404 (server too old) vs 401 (auth failed) vs a
    raw connection error. We deliberately don't pass the response
    body through — Flask's default 404 HTML page would land in the
    GUI info label otherwise.
    """

    finished_ok = pyqtSignal(object, int)
    failed = pyqtSignal(str, int)   # short_msg, http_code (0 if no response)

    def __init__(self, url: str, timeout_s: float = 5.0, peers_url: str = ""):
        """`peers_url`: also fetched, into the answer's "peers" key. A
        server without it says {"missing": True} there; any other failure
        gives None, and never fails the main answer."""
        super().__init__()
        self._url = url
        self._timeout = timeout_s
        self._peers_url = peers_url

    def _peers(self, headers):
        try:
            r = requests.get(self._peers_url, headers=headers, timeout=6.0)
            if r.status_code == 404:
                return {"missing": True}
            data = r.json() if r.status_code == 200 else None
            return data if isinstance(data, dict) else None
        except Exception as exc:
            logger.debug(f"[L2] peers: {exc}")
            return None

    def run(self):
        token = os.environ.get("NETGEN_AUTH_TOKEN", "").strip()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            r = requests.get(self._url, headers=headers, timeout=self._timeout)
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}", 0)
            return
        if r.status_code != 200:
            self.failed.emit(f"HTTP {r.status_code}", r.status_code)
            return
        try:
            answer = r.json()
            if self._peers_url and isinstance(answer, dict):
                answer["peers"] = self._peers(headers)
            self.finished_ok.emit(answer, r.status_code)
        except Exception as exc:
            self.failed.emit(f"bad JSON: {exc}", r.status_code)


class _JsonPostWorker(QThread):
    """v0.3.8: async /api/l2/<proto>/start so the GUI thread isn't
    parked for up to 15 s while the server processes the request.

    Pre-v0.3.8 the start path called `requests.post(timeout=15)`
    synchronously after the dialog accepted — every Start click
    froze the entire client window for up to the full timeout if
    the server was slow or unreachable. The audit (TX/RX flow
    tracking + L2 surface, June 2026) flagged it as a Tier 1 GUI
    block.

    Emits the same (finished_ok, failed) pair `_JsonFetchWorker`
    uses so the consumer can branch on http_code (200 success,
    404 server-too-old, 401/403 auth, anything else generic).
    The response body is passed through on failure so the dialog
    can surface the server's actual error message instead of a
    generic "HTTP 500" — matters for L2 start failures where the
    server's validator carries the specific reason ("invalid MAC",
    "VLAN out of range", etc.)."""

    finished_ok = pyqtSignal(object, int)
    failed = pyqtSignal(str, int)   # body_or_msg, http_code (0 if no response)

    def __init__(self, url: str, json_body=None, timeout_s: float = 15.0):
        super().__init__()
        self._url = url
        self._json = json_body if json_body is not None else {}
        self._timeout = timeout_s

    def run(self):
        token = os.environ.get("NETGEN_AUTH_TOKEN", "").strip()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            r = requests.post(self._url, json=self._json,
                              headers=headers, timeout=self._timeout)
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}", 0)
            return
        if r.status_code != 200:
            # Try to pull the server's structured error message;
            # fall back to a truncated text body so we don't dump
            # Flask's HTML 404 page in a QMessageBox.
            err = ""
            try:
                err = r.json().get("error") or ""
            except Exception:
                pass
            if not err:
                err = (r.text or "")[:200]
            self.failed.emit(err or f"HTTP {r.status_code}", r.status_code)
            return
        try:
            self.finished_ok.emit(r.json() if r.text else {}, r.status_code)
        except Exception as exc:
            self.failed.emit(f"bad JSON: {exc}", r.status_code)


# ====================================================================
# Per-protocol config dialog
# ====================================================================


class _FitStack(QWidget):
    """Shows one of its pages and is as high as that one. A QStackedWidget
    is as high as its highest page, whatever it shows."""

    def __init__(self):
        super().__init__()
        self._pages: List[QWidget] = []
        self._shown = 0
        self._col = QVBoxLayout(self)
        self._col.setContentsMargins(0, 0, 0, 0)

    def addWidget(self, page: QWidget) -> None:
        page.setVisible(not self._pages)
        self._pages.append(page)
        self._col.addWidget(page)

    def currentIndex(self) -> int:
        return self._shown

    def setCurrentIndex(self, idx: int) -> None:
        self._shown = idx
        for n, page in enumerate(self._pages):
            page.setVisible(n == idx)


class _FitScroll(QScrollArea):
    """Asks for the full height of its content, and scrolls only when the
    screen has less. The bar stays in view then: macOS hides it otherwise,
    and nothing says that there is more below."""

    def __init__(self, content: QWidget):
        super().__init__()
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setWidget(content)

    def sizeHint(self):
        return self.widget().sizeHint()

    def minimumSizeHint(self):
        # Never narrower than the content: it scrolls up and down only.
        hint = self.widget().minimumSizeHint()
        hint.setWidth(hint.width()
                      + self.verticalScrollBar().sizeHint().width() + 4)
        hint.setHeight(min(hint.height(), 220))
        return hint

    def resizeEvent(self, event):
        super().resizeEvent(event)
        short = self.height() < self.widget().minimumSizeHint().height()
        self.setVerticalScrollBarPolicy(
            Qt.ScrollBarAlwaysOn if short else Qt.ScrollBarAsNeeded)


class _LacpState(QWidget):
    """The eight flags of a LACP state, by name instead of as one number."""

    FLAGS = (
        (0x01, "Active", "Sends LACP frames without being asked."),
        (0x02, "Short timeout", "Asks the partner for a frame every second."),
        (0x04, "Aggregation", "The port may join a LAG."),
        (0x08, "In sync", "The port is in the right LAG."),
        (0x10, "Collecting", "Takes traffic from the LAG."),
        (0x20, "Distributing", "Sends traffic to the LAG."),
        (0x40, "Defaulted", "Has heard no partner."),
        (0x80, "Expired", "Has lost its partner."),
    )

    def __init__(self, value: int):
        super().__init__()
        grid = QGridLayout(self)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(2)
        self._boxes = {}
        for n, (bit, name, tip) in enumerate(self.FLAGS):
            box = QCheckBox(name)
            box.setToolTip(f"{tip} (bit 0x{bit:02x})")
            self._boxes[bit] = box
            grid.addWidget(box, n // 4, n % 4)
        grid.setColumnStretch(4, 1)
        self.setValue(value)

    def value(self) -> int:
        return sum(bit for bit, box in self._boxes.items() if box.isChecked())

    def setValue(self, value: int) -> None:
        for bit, box in self._boxes.items():
            box.setChecked(bool(value & bit))


class _WheelScrolls(QObject):
    """The mouse wheel scrolls the form. Over a field that the user has not
    clicked it changed the field's value instead, unnoticed."""

    def eventFilter(self, field, event):
        if event.type() == QEvent.Wheel and not field.hasFocus():
            event.ignore()              # on to the scroll area
            return True
        return False


def _snug(label: QLabel) -> QLabel:
    """A note only as high as its text; it used to take all spare height."""
    policy = label.sizePolicy()     # keeps that the height follows the width
    policy.setVerticalPolicy(QSizePolicy.Maximum)
    label.setSizePolicy(policy)
    return label


def _speed_text(mbps) -> str:
    try:
        mbps = int(mbps or 0)
    except (TypeError, ValueError):
        return ""
    if mbps <= 0:
        return ""
    return f"{mbps / 1000:g}G" if mbps >= 1000 else f"{mbps}M"


class _L2ConfigDialog(QDialog):
    """One dialog, multiple protocol-specific field sets via
    QStackedWidget. Pick a protocol → the matching form shows; the
    common fields (iface, duration_s) stay always-visible at the top.

    Returns the start-body dict via `accepted_payload()` after exec_().
    """

    PROTOCOLS = [
        # v0.5.269 (L2-C9): the "consumed by switch" note surfaces
        # a common lab-test surprise — LACPDUs are dropped by IEEE
        # 802.1D bridge filtering at the first switch (dst MAC
        # 01:80:c2:00:00:02 is in the reserved 802.1D range) so an
        # operator running two netgen boxes on either side of a
        # switch will not see LACPDUs cross. Same class as STP —
        # LACP terminates on the switch's PAgP/LACP module, it
        # doesn't transit.
        ("lacp", "LACP — Slow Protocols LAG partner (bridge-consumed)"),
        ("lldp", "LLDP — Neighbour discovery advertiser"),
        ("vrrp", "VRRP — First-hop redundancy"),
        ("igmp", "IGMP — Multicast group reports"),
        ("pim",  "PIM Hello — Multicast adjacency"),
        ("bfd",  "BFD — Bidirectional Forwarding Detection (RFC 5880)"),
    ]

    # How the numbers go on from port to port, when several are chosen.
    # The first entry is the usual one for the protocol.
    PER_PORT = {
        "lacp": (("bundle", "One LAG: all ports show the same device"),
                 ("same", "Separate: each port is a device of its own")),
        "lldp": (("same", "One device; each port sends its own name, "
                          "unless Port ID is filled in"),),
        "vrrp": (("count", "Count up the VRID and the virtual IPs"),
                 ("same", "Same VRID and virtual IPs on every port")),
        "igmp": (("same", "Same group on every port"),
                 ("count", "Count up the group")),
        "pim": (("same", "Same settings, each port's own address"),
                ("count", "Count up the source IP and generation ID")),
        "bfd": (("same", "Same peer IP on every port"),
                ("count", "Count up the peer IP")),
    }

    def __init__(self, parent=None, default_iface: str = "",
                 ports: Optional[List[Dict[str, Any]]] = None,
                 selected: Optional[List[str]] = None,
                 protocol: str = "", server: str = "",
                 management_known: bool = True):
        """`ports`: the server's ports to choose from, each {"iface", "up",
        "speed_mbps", "mac", "management", "management_why", "virtual",
        "neighbor"}. Without them the port is typed in. `selected`: the ones
        ticked at first. `management_known`: whether the server said which
        port it is reached through; "All" can't leave it out otherwise."""
        super().__init__(parent)
        self.setWindowTitle("Start L2 emulation")
        # v0.5.353 (audit ui-cramp): IGMP `_igmp_type_code` placeholder
        # is 102 chars; at 560px it clipped mid-word.
        self.setMinimumWidth(880)
        self._payload: Optional[Dict[str, Any]] = None
        self._ports = {p["iface"]: p for p in (ports or [])}
        self._management_known = management_known
        self._per_port_choice: Dict[str, str] = {}      # {protocol: chosen}
        self._needed = 0                # the height at the last _fit()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 14, 16, 14)
        outer.setSpacing(10)

        self._proto_combo = QComboBox()
        for key, label in self.PROTOCOLS:
            self._proto_combo.addItem(label, key)
        self._proto_combo.currentIndexChanged.connect(self._on_protocol_changed)
        top = QHBoxLayout()
        top.addWidget(QLabel("Protocol:"))
        top.addWidget(self._proto_combo, 1)
        if server:
            where = QLabel(f"on {server}")
            where.setTextFormat(Qt.PlainText)
            where.setStyleSheet("color: #64748b;")
            top.addWidget(where)
        outer.addLayout(top)

        # Left: where to send. Right: what to send.
        body = QHBoxLayout()
        body.setSpacing(12)
        outer.addLayout(body, 1)
        left = QWidget()        # like the right side, so that both line up
        where_col = QVBoxLayout(left)
        where_col.setContentsMargins(0, 0, 0, 0)
        where_col.addWidget(
            self._build_ports_box(default_iface, selected or []))
        body.addWidget(left, 0 if not self._ports else 2)
        right = QWidget()
        what = QVBoxLayout(right)
        what.setContentsMargins(0, 0, 0, 0)
        what.setSpacing(10)
        self._scroll = _FitScroll(right)
        body.addWidget(self._scroll, 3)

        # Duration, tags and scale: the same for every protocol.
        self._duration_spin = QDoubleSpinBox()
        self._duration_spin.setRange(0.0, 86400.0)
        self._duration_spin.setSpecialValueText("forever")
        self._duration_spin.setSuffix(" s")
        self._duration_spin.setValue(0.0)   # 0 = forever

        # Inline 802.1Q encapsulation (Spirent-style) — applies to ALL
        # protocols. 0 = untagged. When set, the frame egresses VLAN-tagged
        # straight off the chosen interface; no pre-created vlanN subif
        # needed. PCP is the 802.1p priority (0-7).
        self._vlan_id_spin = QSpinBox()
        self._vlan_id_spin.setRange(0, 4094)
        self._vlan_id_spin.setValue(0)
        self._vlan_id_spin.setSpecialValueText("untagged")
        self._vlan_id_spin.setToolTip(
            "802.1Q VLAN ID for the emulated frames. 0 = untagged. Set this "
            "to send tagged frames without creating a vlanN subinterface."
        )
        self._vlan_pcp_spin = QSpinBox()
        self._vlan_pcp_spin.setRange(0, 7)
        self._vlan_pcp_spin.setValue(0)
        self._vlan_pcp_spin.setToolTip("802.1p priority (PCP), 0-7. Only used when VLAN ID > 0.")

        # 802.1ad / QinQ outer (S-VLAN) tag — 0.2.60. Set > 0 to add a
        # second outer tag (TPID 0x88a8); the field above becomes the
        # inner C-VLAN in that case. An outer-without-inner is rejected
        # at submit time because it isn't valid 802.1ad.
        self._outer_vlan_id_spin = QSpinBox()
        self._outer_vlan_id_spin.setRange(0, 4094)
        self._outer_vlan_id_spin.setValue(0)
        self._outer_vlan_id_spin.setSpecialValueText("single tag")
        self._outer_vlan_id_spin.setToolTip(
            "802.1ad outer (S-VLAN) tag for QinQ double-tagging. 0 = single "
            "tagged (uses the VLAN ID above only). When set, the inner tag "
            "is the VLAN ID above and the outer tag is added with TPID "
            "0x88a8 (IEEE 802.1ad)."
        )
        self._outer_vlan_pcp_spin = QSpinBox()
        self._outer_vlan_pcp_spin.setRange(0, 7)
        self._outer_vlan_pcp_spin.setValue(0)
        self._outer_vlan_pcp_spin.setToolTip(
            "802.1p priority on the outer (S-VLAN) tag, 0-7. Only used "
            "when Outer VLAN ID > 0."
        )

        # v0.5.271 (L2-E1): scale count. When > 1 the server spawns
        # N sessions on this interface with per-protocol identity
        # increments (VRID++, group last-octet ++, discriminator ++,
        # chassis-ID suffix, etc.). Capped at 500 server-side.
        self._scale_count_spin = QSpinBox()
        self._scale_count_spin.setRange(1, 500)
        self._scale_count_spin.setValue(1)
        self._scale_count_spin.setSpecialValueText("single session")
        self._scale_count_spin.setToolTip(
            "Emulate N instances of this protocol on the interface.\n"
            "\n"
            "The server increments per-protocol identity fields per "
            "instance so N distinct rows land in the peer's state "
            "table:\n"
            "  • LLDP  — chassis_id/port_id/system_name gain a -N suffix\n"
            "  • LACP  — system_mac last-octet + port_number ++\n"
            "  • VRRP  — VRID + virtual_ips[last-octet] ++\n"
            "  • IGMP  — group last-octet ++ (e.g. 239.1.1.1 → .N)\n"
            "  • PIM   — src_ip last-octet + generation_id ++\n"
            "  • BFD   — dst_ip + my_discriminator ++\n"
            "\n"
            "Per-instance failures don't abort the fan-out — the "
            "operator gets back partial-success. 500 sessions at most, "
            "all ports together."
        )
        self._scale_count_spin.valueChanged.connect(self._on_ports_changed)

        # Per-protocol stack
        self._stack = _FitStack()
        self._stack.addWidget(self._build_lacp_panel())
        self._stack.addWidget(self._build_lldp_panel())
        self._stack.addWidget(self._build_vrrp_panel())
        self._stack.addWidget(self._build_igmp_panel())
        self._stack.addWidget(self._build_pim_panel())
        self._stack.addWidget(self._build_bfd_panel())
        what.addWidget(self._stack)
        what.addWidget(self._build_common_box())
        what.addStretch(1)
        for form in self.findChildren(QFormLayout):
            # The style of macOS keeps text fields at their smallest width.
            form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
            form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self._wheel = _WheelScrolls(self)
        for kind in (QAbstractSpinBox, QComboBox):
            for field in right.findChildren(kind):
                # The usual policy gives the focus to what the wheel is over.
                field.setFocusPolicy(Qt.StrongFocus)
                field.installEventFilter(self._wheel)

        # What a click on Start will do.
        self._summary = QLabel("")
        self._summary.setStyleSheet("color: #475569;")
        self._summary.setWordWrap(True)
        outer.addWidget(self._summary)

        # Buttons
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        ok_btn = self._ok_btn = buttons.button(QDialogButtonBox.Ok)
        ok_btn.setText("Start")
        ok_btn.setStyleSheet(
            "QPushButton { background-color: #16a34a; color: white; "
            "font-weight: 600; padding: 5px 18px; border-radius: 4px; } "
            "QPushButton:hover { background-color: #15803d; } "
            "QPushButton:disabled { background-color: #cbd5e1; }"
        )
        # v0.2.84: Preview frame button — destructive role so Qt
        # doesn't treat it as Apply/OK. Calls _on_preview which builds
        # the body the same way _on_accept does (minus the validation
        # rejects), hands it to utils.l2_protocols.build_preview_frame,
        # and shows scapy.summary() + hex in a modal.
        preview_btn = QPushButton("Preview frame…")
        preview_btn.setStyleSheet(
            "QPushButton { background-color: #ffffff; color: #334155; "
            "border: 1px solid #cbd5e1; padding: 5px 14px; "
            "border-radius: 4px; } "
            "QPushButton:hover { background-color: #f1f5f9; }"
        )
        preview_btn.setToolTip(
            "Build the first frame this configuration will emit and "
            "show the scapy summary + hex dump — verify MAC mapping, "
            "VLAN nesting, etc. before clicking Start."
        )
        preview_btn.clicked.connect(self._on_preview)
        buttons.addButton(preview_btn, QDialogButtonBox.ActionRole)
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)

        at = self._proto_combo.findData(protocol)
        if at > 0:
            self._proto_combo.setCurrentIndex(at)
        else:
            self._on_protocol_changed(0)
        self._on_ports_changed()

    # ------------------------------------------------------------- ports
    def _build_ports_box(self, default_iface: str,
                         selected: List[str]) -> QWidget:
        box = QGroupBox("Ports")
        col = QVBoxLayout(box)
        col.setSpacing(6)
        self._port_tree = QTreeWidget()
        self._port_tree.setHeaderLabels(["Port", "Link", "Connected to"])
        self._port_tree.setRootIsDecorated(False)
        self._port_tree.setSelectionMode(QAbstractItemView.NoSelection)
        self._port_tree.setMinimumWidth(380)
        for name, p in self._ports.items():
            link = "up" if p.get("up") else "down"
            speed = _speed_text(p.get("speed_mbps")) if p.get("up") else ""
            shown = name + (" (management)" if p.get("management") else "")
            item = QTreeWidgetItem([shown, f"{link} {speed}".strip(),
                                    p.get("neighbor") or ""])
            item.setData(0, Qt.UserRole, name)
            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            item.setCheckState(0, Qt.Checked if name in selected
                               else Qt.Unchecked)
            if not p.get("up"):
                item.setForeground(1, QColor("#b91c1c"))
            tip = html.escape(name)
            if p.get("neighbor"):
                tip += f"<br>Connected to {html.escape(p['neighbor'])}"
            if p.get("management"):
                why = p.get("management_why") or (
                    "the server is reached through it")
                tip += (f"<br>Careful: {html.escape(why)}. “All” leaves this "
                        "port out; tick it if you mean it.")
                item.setForeground(0, QColor("#b45309"))
            for c in range(3):
                item.setToolTip(c, f"<span>{tip}</span>")
            self._port_tree.addTopLevelItem(item)
        self._port_tree.itemChanged.connect(lambda *_: self._on_ports_changed())
        head = self._port_tree.header()
        head.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        head.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        head.setStretchLastSection(True)

        quick = QHBoxLayout()
        quick.setSpacing(6)
        for text, tip, wanted in (
            ("All", "Every network card of the server, except the port "
                    "through which the server itself is reached.",
             lambda p: not p.get("management") and not p.get("virtual")),
            ("With link", "The same, but only ports whose link is up.",
             lambda p: p.get("up") and not p.get("management")
             and not p.get("virtual")),
            ("None", "Untick every port.", lambda p: False),
        ):
            btn = QPushButton(text)
            btn.setAutoDefault(False)
            btn.setToolTip(tip)
            btn.clicked.connect(lambda _c=False, w=wanted: self._tick(w))
            if text != "None" and not self._management_known:
                btn.setEnabled(False)
                btn.setToolTip(
                    "The server has not said which port it is reached "
                    "through, so this could cut you off. Close the dialog, "
                    "tick “Find peers” and try again, or choose the ports "
                    "one by one.")
            quick.addWidget(btn)
        quick.addStretch(1)
        self._port_count = QLabel("")
        self._port_count.setStyleSheet("color: #64748b;")
        quick.addWidget(self._port_count)
        col.addLayout(quick)
        col.addWidget(self._port_tree, 1)

        # Ports that are not in the list: a bond, a VLAN interface, or any
        # port when the list is not known.
        self._iface_input = QLineEdit()
        self._iface_input.setToolTip(
            "Names of network interfaces on the server, separated by commas.")
        other = QHBoxLayout()
        other.addWidget(QLabel("Other port:" if self._ports else "Port:"))
        other.addWidget(self._iface_input, 1)
        col.addLayout(other)
        if self._ports:
            self._iface_input.setPlaceholderText("such as bond0 or vlan100")
            self._iface_input.setText(", ".join(
                n for n in selected if n not in self._ports))
        else:
            self._iface_input.setPlaceholderText("such as eth0; several with commas")
            self._iface_input.setText(
                ", ".join(selected) or default_iface or "eth0")
            self._port_tree.hide()
            self._port_count.hide()
            for i in range(quick.count()):
                w = quick.itemAt(i).widget()
                if w is not None:
                    w.hide()
            col.addStretch(1)
        self._iface_input.textChanged.connect(self._on_ports_changed)
        return box

    def _tick(self, wanted) -> None:
        self._port_tree.blockSignals(True)
        for i in range(self._port_tree.topLevelItemCount()):
            item = self._port_tree.topLevelItem(i)
            on = bool(wanted(self._ports[item.data(0, Qt.UserRole)]))
            item.setCheckState(0, Qt.Checked if on else Qt.Unchecked)
        self._port_tree.blockSignals(False)
        self._port_tree.viewport().update()
        self._sync_port_id()
        self._on_ports_changed()

    def chosen_ports(self) -> List[str]:
        """The ports to start on, in the order of the list."""
        out = [self._port_tree.topLevelItem(i).data(0, Qt.UserRole)
               for i in range(self._port_tree.topLevelItemCount())
               if self._port_tree.topLevelItem(i).checkState(0) == Qt.Checked]
        out += _re.split(r"[\s,;]+", self._iface_input.text().strip())
        return list(dict.fromkeys(p for p in out if p))

    def _on_ports_changed(self, *_args) -> None:
        if not hasattr(self, "_ok_btn"):
            return                      # still being built
        ports = self.chosen_ports()
        n, each = len(ports), self._scale_count_spin.value()
        self._port_count.setText(f"{n} chosen")
        self._per_port_label.setVisible(n > 1)
        self._per_port_combo.setVisible(n > 1)
        if self.isVisible():
            # The row above, or a longer summary, may need more room.
            QTimer.singleShot(0, lambda: self._fit(again=True))
        self._ok_btn.setText(f"Start on {n} ports" if n > 1 else "Start")
        self._ok_btn.setEnabled(n > 0)
        name = self._proto_combo.currentData().upper()
        if not n:
            text = "Choose at least one port."
        elif n * each > 500:
            text = (f"{n} ports with {each} sessions each are {n * each} "
                    "sessions. The server runs 500 at most.")
            self._ok_btn.setEnabled(False)
        else:
            text = f"{name} on {', '.join(ports[:4])}"
            text += f" and {n - 4} more" if n > 4 else ""
            if n * each > 1:
                text += f": {n * each} sessions"
            down = [p for p in ports if p in self._ports
                    and not self._ports[p].get("up")]
            if down:
                text += (f". No link on {', '.join(down[:4])}"
                         + (" and others" if len(down) > 4 else "")
                         + ": nothing can be sent there yet")
            text += "."
        self._summary.setTextFormat(Qt.PlainText)
        self._summary.setText(text)

    def _build_common_box(self) -> QWidget:
        box = QGroupBox("Tags, time and scale")
        grid = QGridLayout(box)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)

        def put(row, col, text, field):
            label = QLabel(text)
            label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            grid.addWidget(label, row, col)
            grid.addWidget(field, row, col + 1)
            return label
        put(0, 0, "VLAN ID:", self._vlan_id_spin)
        put(0, 2, "Priority:", self._vlan_pcp_spin)
        put(1, 0, "Outer VLAN ID:", self._outer_vlan_id_spin)
        put(1, 2, "Priority:", self._outer_vlan_pcp_spin)
        put(0, 4, "Duration:", self._duration_spin)
        put(1, 4, "Sessions per port:", self._scale_count_spin)
        self._per_port_combo = QComboBox()
        self._per_port_combo.setToolTip(
            "What changes from port to port when you start on several.")
        self._per_port_combo.activated.connect(
            lambda _i: self._per_port_choice.__setitem__(
                self._proto_combo.currentData(),
                self._per_port_combo.currentData()))
        self._per_port_label = put(2, 0, "On several ports:", self._per_port_combo)
        grid.addWidget(self._per_port_combo, 2, 1, 1, 5)
        for spin in (self._vlan_id_spin, self._outer_vlan_id_spin,
                     self._duration_spin, self._scale_count_spin):
            spin.setMinimumWidth(118)
        grid.setColumnStretch(6, 1)
        return box

    # ------------------------------------------------------------------
    def _on_protocol_changed(self, idx: int):
        self._stack.setCurrentIndex(idx)
        self._per_port_combo.clear()
        proto = self._proto_combo.currentData()
        for key, label in self.PER_PORT[proto]:
            self._per_port_combo.addItem(label, key)
        self._per_port_combo.setCurrentIndex(max(
            0, self._per_port_combo.findData(self._per_port_choice.get(proto))))
        self._stack.updateGeometry()
        self._on_ports_changed()
        QTimer.singleShot(0, self._fit)

    def showEvent(self, event):
        super().showEvent(event)
        self._fit()

    def _fit(self, again: bool = False) -> None:
        """As high as the content needs, but never higher than the screen,
        and with all of it on the screen. `again`: only the room that is
        newly needed; the user may have chosen the size and the place."""
        try:
            self._scroll.widget().layout().activate()
            self._scroll.updateGeometry()
            self.layout().activate()
            # Wide enough for this page: it scrolls up and down only.
            screen, old = self._screen(), self.frameGeometry()
            self.setMinimumWidth(max(880, self.minimumSizeHint().width()))
            need = self.sizeHint().height()
            if again:
                # The row that comes and goes counts once.
                more, self._needed = need - self._needed, max(self._needed, need)
                room = max(0, min(more, need - self.height(),
                                  self._room() - self.height()))
                self.resize(self.width(), self.height() + room)
                # What it grew over the edge of the screen, it goes back.
                now = self.frameGeometry()
                up = min(room, now.bottom() - screen.bottom(),
                         now.top() - screen.top())
                left = (min(now.right() - screen.right(),
                            now.left() - screen.left())
                        if old.right() <= screen.right() else 0)
                if up > 0 or left > 0:
                    self.move(self.x() - max(0, left), self.y() - max(0, up))
                return
            self._needed = need
            self.resize(max(self.width(), 1060), min(need, self._room()))
            if self.isVisible():
                me = self.frameGeometry()
                self.move(
                    max(screen.left(), min(
                        me.left(), screen.right() + 1 - me.width())),
                    max(screen.top(), min(
                        me.top(), screen.bottom() + 1 - me.height())))
        except RuntimeError:
            pass                        # closed in the meantime

    def _room(self) -> int:
        """The height that the screen has for this window."""
        return self._screen().height() - 60

    def _screen(self):
        return QApplication.desktop().availableGeometry(self)

    # ------------------------------------------------------------------
    def _build_lacp_panel(self) -> QWidget:
        w = QGroupBox("LACP parameters")
        _outer = QVBoxLayout(w)
        # v0.5.270 (L2-D1): in-dialog warning banner. LACPDUs are
        # sent to 01:80:c2:00:00:02 which is inside the IEEE 802.1D
        # "reserved" range 01:80:c2:00:00:00-0F — bridges filter this
        # entire block per §7.12.6. Frames egress fine but the FIRST
        # switch consumes them into its own LACP state machine
        # instead of forwarding. Two netgen boxes on either side of
        # a switch will never see each other's LACPDUs; the only
        # valid topologies are:
        #   • netgen ↔ switch (LAG negotiation with the switch)
        #   • netgen ↔ back-to-back netgen (direct cable, no bridge)
        _warn = QLabel(
            "⚠ <b>Only the next device sees LACP.</b> A switch keeps the "
            "frames for itself, so this works with the switch on the "
            "cable or back-to-back with another netgen, but not between "
            "two netgen servers across a switch."
        )
        _warn.setToolTip(
            "LACP frames go to 01:80:c2:00:00:02, which a bridge never "
            "passes on (IEEE 802.1D)."
        )
        _warn.setTextFormat(Qt.RichText)
        _warn.setWordWrap(True)
        _warn.setStyleSheet(
            "background-color: #fef3c7; border: 1px solid #f59e0b; "
            "color: #92400e; padding: 6px 10px; border-radius: 4px; "
            "font-size: 11px;"
        )
        _outer.addWidget(_snug(_warn))
        _form_holder = QWidget()
        f = WideForm(_form_holder)
        _outer.addWidget(_form_holder)
        # v0.5.269 (L2-C7): default blank → server derives System MAC
        # from the egress interface. Same MAC-flap prevention pattern
        # v0.5.268 (L2-B5) applied to LLDP: two netgen boxes trunked
        # into the same switch with the shared documentation MAC
        # 00:11:22:33:44:01 both looked like the same LACP Actor,
        # and the switch's LAG state machine collapsed both ports
        # into one bundle candidate.
        self._lacp_system_mac = QLineEdit("")
        self._lacp_system_mac.setPlaceholderText(
            "leave blank to auto-derive from interface MAC"
        )
        self._lacp_system_mac.setToolTip(
            "LACP Actor System MAC — must be locally unique per host, "
            "otherwise the switch's LAG state machine treats two "
            "boxes as one Actor and neither aggregates. Leave blank "
            "to source from the egress interface's hardware address."
        )
        self._lacp_system_priority = QSpinBox()
        self._lacp_system_priority.setRange(0, 65535)
        self._lacp_system_priority.setValue(32768)
        self._lacp_key = QSpinBox()
        self._lacp_key.setRange(0, 65535)
        self._lacp_key.setValue(1)
        self._lacp_port_priority = QSpinBox()
        self._lacp_port_priority.setRange(0, 65535)
        self._lacp_port_priority.setValue(32768)
        self._lacp_port_number = QSpinBox()
        self._lacp_port_number.setRange(0, 65535)
        self._lacp_port_number.setValue(1)
        self._lacp_state = _LacpState(0x05)
        self._lacp_fast = QCheckBox("Send every second (else every 30 s)")
        self._lacp_fast.setToolTip(
            "Also asks the partner for a frame every second (Short timeout)."
        )

        f.addRow("System MAC:", self._lacp_system_mac)
        f.addRow("System Priority:", self._lacp_system_priority)
        f.addRow("Key:", self._lacp_key)
        f.addRow("Port Priority:", self._lacp_port_priority)
        f.addRow("Port Number:", self._lacp_port_number)
        f.addRow("State:", self._lacp_state)
        f.addRow("Timing:", self._lacp_fast)
        self._lacp_join = QCheckBox("Join the LAG of the partner")
        self._lacp_join.setChecked(True)
        self._lacp_join.setToolTip(
            "In sync, Collecting and Distributing follow the partner, so that "
            "a switch takes the port into its LAG. Without it only the flags "
            "above are sent."
        )
        f.addRow("Partner:", self._lacp_join)
        return w

    def _build_lldp_panel(self) -> QWidget:
        w = QGroupBox("LLDP parameters")
        f = WideForm(w)
        # v0.5.268 (L2-B3 + L2-B4): two netgen boxes on the same broadcast
        # domain must not both be "netgen-host": a switch folds them into
        # one neighbor. v0.5.432: nor the name of this computer, which was
        # the same for all servers. Blank: each server's own name.
        self._lldp_chassis_id = QLineEdit()
        self._lldp_chassis_id.setPlaceholderText("the server's own name")
        self._lldp_chassis_id.setToolTip(
            "LLDP Chassis ID TLV — locally unique per host. Two "
            "netgen boxes with the same value fold into one neighbor "
            "entry on the switch. Blank: the name of the server."
        )

        # v0.5.268 (L2-B2): default Port ID to the current Interface
        # field. LLDP's Port ID TLV is what `show lldp neighbors`
        # on the peer switch displays for "connected port on the
        # remote chassis" — hardcoding it to "eth0" always lied.
        # Auto-track the Interface field via textChanged so the
        # operator sees the right Port ID even if they change the
        # interface after opening the dialog. Only auto-update when
        # the operator hasn't manually edited Port ID.
        self._lldp_port_id = QLineEdit(self._iface_input.text().strip())
        self._lldp_port_id_manually_edited = False
        self._lldp_port_id.setToolTip(
            "LLDP Port ID TLV — the remote switch shows this in its "
            "`show lldp neighbors` output as the port on our side. "
            "Auto-tracks the Interface field unless you edit it."
        )
        def _mark_port_id_edited(_txt: str) -> None:
            # Only fire on user-driven edits, not our own setText calls.
            self._lldp_port_id_manually_edited = True
        self._lldp_port_id.textEdited.connect(_mark_port_id_edited)
        def _sync_port_id_from_iface(*_args) -> None:
            if self._lldp_port_id_manually_edited:
                return
            # With several ports it stays blank: each sends its own name.
            _chosen = self.chosen_ports()
            self._lldp_port_id.blockSignals(True)
            try:
                self._lldp_port_id.setText(
                    _chosen[0] if len(_chosen) == 1 else "")
            finally:
                self._lldp_port_id.blockSignals(False)
        self._lldp_port_id.setPlaceholderText("each port's own name")
        self._iface_input.textChanged.connect(_sync_port_id_from_iface)
        self._port_tree.itemChanged.connect(_sync_port_id_from_iface)
        self._sync_port_id = _sync_port_id_from_iface
        _sync_port_id_from_iface()

        self._lldp_system_name = QLineEdit()
        self._lldp_system_name.setPlaceholderText("the server's own name")
        self._lldp_system_name.setToolTip(
            "LLDP System Name TLV — displayed by neighbor switches "
            "as the remote system name. Blank: the name of the server."
        )
        self._lldp_system_description = QLineEdit("Netgen L2 emulator")
        self._lldp_ttl = QSpinBox()
        self._lldp_ttl.setRange(0, 65535)
        self._lldp_ttl.setValue(120)
        self._lldp_interval = QDoubleSpinBox()
        self._lldp_interval.setRange(1.0, 3600.0)
        self._lldp_interval.setValue(30.0)
        self._lldp_interval.setSuffix(" s")

        # v0.5.268 (L2-B5): default Source MAC to blank so the
        # server derives it from the interface's own MAC. The
        # pre-fix hardcoded `00:11:22:33:44:02` was a
        # documentation MAC — two netgen boxes on the same L2
        # domain both emitted LLDP with it, causing MAC-flap
        # alarms on the neighbor switch. Same fix pattern the
        # v0.5.252 audit applied to the VRRP dialog's Source MAC
        # (RFC 5798 auto-derive).
        self._lldp_src_mac = QLineEdit("")
        self._lldp_src_mac.setPlaceholderText(
            "leave blank to auto-derive from interface MAC"
        )
        self._lldp_src_mac.setToolTip(
            "Ethernet source MAC. Leave blank to use the interface's "
            "own hardware address (recommended — prevents MAC-flap "
            "alarms on switches when multiple netgen boxes share "
            "an L2 domain)."
        )

        f.addRow("Chassis ID:", self._lldp_chassis_id)
        f.addRow("Port ID:", self._lldp_port_id)
        f.addRow("System Name:", self._lldp_system_name)
        f.addRow("System Description:", self._lldp_system_description)
        f.addRow("TTL:", self._lldp_ttl)
        f.addRow("Interval:", self._lldp_interval)
        f.addRow("Source MAC:", self._lldp_src_mac)
        return w

    def _build_vrrp_panel(self) -> QWidget:
        w = QGroupBox("VRRP parameters")
        f = WideForm(w)
        self._vrrp_version = QComboBox()
        self._vrrp_version.addItem("v3", 3)
        self._vrrp_version.addItem("v2 (IPv4 only)", 2)
        self._vrrp_family = QComboBox()
        self._vrrp_family.addItem("IPv4", "ipv4")
        self._vrrp_family.addItem("IPv6 (v3 only)", "ipv6")
        self._vrrp_vrid = QSpinBox()
        self._vrrp_vrid.setRange(1, 255)
        self._vrrp_vrid.setValue(1)
        self._vrrp_priority = QSpinBox()
        self._vrrp_priority.setRange(1, 255)
        self._vrrp_priority.setValue(100)
        self._vrrp_priority.setToolTip(
            "1-254: non-owner; 255 = owner of the virtual IP (highest preempt)"
        )
        self._vrrp_virtual_ips = QLineEdit("192.168.1.100")
        self._vrrp_virtual_ips.setPlaceholderText(
            "Comma-separated virtual IPs (e.g. 192.168.1.254,192.168.1.253)"
        )
        # v0.5.269 (L2-C4): blank Source IP → server auto-derives from
        # egress interface's primary IPv4. Real FRR/keepalived peers
        # RPF-check the advertisement — hardcoded 10.0.0.1 that doesn't
        # match the iface got dropped as "unknown source".
        self._vrrp_src_ip = QLineEdit("")
        self._vrrp_src_ip.setPlaceholderText(
            "leave blank to auto-derive from interface primary IPv4"
        )
        self._vrrp_src_ip.setToolTip(
            "RFC 5798 §5.2.4: source IP is the master's physical IP, "
            "not the virtual IP. Real VRRP peers RPF-check this. Leave "
            "blank so the server reads the egress interface's IP."
        )
        self._vrrp_src_mac = QLineEdit("")
        self._vrrp_src_mac.setPlaceholderText(
            "auto — VRRP virtual MAC 00:00:5e:00:01:<vrid> (leave blank)"
        )
        self._vrrp_src_mac.setToolTip(
            "Leave blank to source advertisements from the RFC 5798 virtual "
            "router MAC (00:00:5e:00:01:<vrid> for IPv4, …:02:<vrid> for IPv6) "
            "— what a real VRRP master uses. Only set this to override."
        )
        self._vrrp_interval = QDoubleSpinBox()
        self._vrrp_interval.setRange(0.1, 60.0)
        self._vrrp_interval.setValue(1.0)
        self._vrrp_interval.setSuffix(" s")

        # v0.2.83: VRRPv2 authentication (RFC 3768 §5.3.6). VRRPv3
        # (RFC 5798 §5.1) deprecated auth; the fields disable for v3
        # with a tooltip explaining why.
        self._vrrp_auth_type = QComboBox()
        self._vrrp_auth_type.addItem("0 — None (default)", 0)
        self._vrrp_auth_type.addItem("1 — Simple Text Password", 1)
        self._vrrp_auth_type.addItem("2 — IP Auth Header (deprecated)", 2)
        self._vrrp_auth_type.setToolTip(
            "VRRPv2 authentication type (RFC 3768 §5.3.6).\n"
            "  • 0: No Authentication — the common case.\n"
            "  • 1: Simple Text Password — auth_data filled into the\n"
            "    8-byte auth1/auth2 fields (NUL-padded if shorter).\n"
            "  • 2: IP Authentication Header — type byte only; the AH\n"
            "    payload itself is IPsec's responsibility.\n"
            "\n"
            "VRRPv3 (RFC 5798 §5.1) removed authentication from the\n"
            "protocol. When Version = v3 these fields are disabled."
        )
        self._vrrp_auth_data = QLineEdit("")
        self._vrrp_auth_data.setPlaceholderText(
            "up to 8 ASCII chars; padded with NUL"
        )
        self._vrrp_auth_data.setMaxLength(8)
        self._vrrp_auth_data.setToolTip(
            "Simple Text Password for VRRPv2 auth_type=1. Truncated to "
            "8 bytes; right-padded with NUL bytes."
        )

        # Wire the version combo so v3 disables both auth fields with
        # a tooltip explaining the RFC 5798 §5.1 deprecation.
        def _on_version_changed():
            is_v2 = self._vrrp_version.currentData() == 2
            self._vrrp_auth_type.setEnabled(is_v2)
            self._vrrp_auth_data.setEnabled(is_v2)
            if not is_v2:
                # Keep the existing tooltip but prepend an explanation
                # the operator sees on hover.
                disabled_tip = (
                    "Disabled because VRRPv3 (RFC 5798 §5.1) removed "
                    "authentication from the protocol. Switch Version to "
                    "v2 to use VRRPv2 auth fields."
                )
                self._vrrp_auth_type.setToolTip(disabled_tip)
                self._vrrp_auth_data.setToolTip(disabled_tip)
        self._vrrp_version.currentIndexChanged.connect(
            lambda _i: _on_version_changed()
        )

        f.addRow("Version:", self._vrrp_version)
        f.addRow("Family:", self._vrrp_family)
        f.addRow("VRID:", self._vrrp_vrid)
        f.addRow("Priority:", self._vrrp_priority)
        f.addRow("Virtual IPs:", self._vrrp_virtual_ips)
        f.addRow("Source IP:", self._vrrp_src_ip)
        f.addRow("Source MAC:", self._vrrp_src_mac)
        f.addRow("Advertisement interval:", self._vrrp_interval)
        f.addRow("Auth type:", self._vrrp_auth_type)
        f.addRow("Auth data:", self._vrrp_auth_data)
        # Apply the initial enabled state based on the default version.
        _on_version_changed()
        return w

    def _build_igmp_panel(self) -> QWidget:
        w = QGroupBox("IGMP parameters")
        _outer = QVBoxLayout(w)
        # v0.5.270 (L2-D2): snooping-behavior note. IGMP Reports and
        # Queries reach the switch's snooping table (that's what
        # v0.5.269 L2-C1's Router Alert fix restored) but they do
        # NOT auto-flood to other listening ports — a switch with
        # IGMP snooping ON forwards multicast for group G only to
        # ports that already sent a Report for G. So "tcpdump on
        # box B" won't see box A's IGMP reports unless box B has
        # ALSO sent a Report for the same group (i.e. joined). This
        # is switch behavior, not a netgen bug.
        _note = QLabel(
            "ℹ <b>IGMP snooping note.</b> Switches with snooping "
            "enabled forward multicast for group <i>G</i> only to "
            "ports that already sent a Report for <i>G</i>. Verify "
            "via <code>show ip igmp snooping groups</code> on the "
            "switch — <code>tcpdump</code> on a non-joined peer "
            "port will not see these reports. Type code <code>0x11</code> "
            "sends a query instead, which primes the snooping tables."
        )
        _note.setTextFormat(Qt.RichText)
        _note.setWordWrap(True)
        _note.setStyleSheet(
            "background-color: #dbeafe; border: 1px solid #3b82f6; "
            "color: #1e40af; padding: 6px 10px; border-radius: 4px; "
            "font-size: 11px;"
        )
        _outer.addWidget(_snug(_note))
        _form_holder = QWidget()
        f = WideForm(_form_holder)
        _outer.addWidget(_form_holder)
        self._igmp_version = QComboBox()
        self._igmp_version.addItem("v1 (RFC 1112)", 1)
        self._igmp_version.addItem("v2 (RFC 2236)", 2)
        self._igmp_version.addItem("v3 (RFC 3376)", 3)
        self._igmp_version.setCurrentIndex(1)  # default v2 (unchanged)
        self._igmp_group = QLineEdit("239.1.1.1")
        self._igmp_group.setToolTip(
            "Multicast group address (IPv4). Use 0.0.0.0 for an IGMPv2 "
            "General Query (RFC 2236 §3) — all stations report their "
            "memberships. Otherwise specify the group you're "
            "joining / leaving / querying."
        )
        self._igmp_type_code = QLineEdit("")
        self._igmp_type_code.setPlaceholderText(
            "(default: 0x12 Report for v1, 0x16 for v2, 0x22 for v3 "
            "— override to 0x17 for Leave or 0x11 for Query)"
        )
        # v0.5.269 (L2-C4/C5): blank defaults → server auto-derives
        # from egress iface. Snooping switches with
        # `router-alert-check` (Cisco default) also drop reports where
        # the source doesn't map back to a directly-connected host —
        # a hardcoded 10.0.0.10 that isn't on any port silently
        # failed. See utils.l2_protocols._iface_primary_ipv4.
        self._igmp_src_ip = QLineEdit("")
        self._igmp_src_ip.setPlaceholderText(
            "leave blank to auto-derive from interface primary IPv4"
        )
        self._igmp_src_mac = QLineEdit("")
        self._igmp_src_mac.setPlaceholderText(
            "leave blank to auto-derive from interface MAC"
        )
        self._igmp_interval = QDoubleSpinBox()
        self._igmp_interval.setRange(1.0, 3600.0)
        self._igmp_interval.setValue(60.0)
        self._igmp_interval.setSuffix(" s")

        f.addRow("Version:", self._igmp_version)
        f.addRow("Group:", self._igmp_group)
        f.addRow("Type code (override):", self._igmp_type_code)
        f.addRow("Source IP:", self._igmp_src_ip)
        f.addRow("Source MAC:", self._igmp_src_mac)
        f.addRow("Interval:", self._igmp_interval)
        return w

    def _build_pim_panel(self) -> QWidget:
        w = QGroupBox("PIM Hello parameters")
        _outer = QVBoxLayout(w)
        # v0.5.270 (L2-D3): peer-requirement note. PIM Hello only
        # produces observable results on a peer router that has PIM
        # enabled on the receiving interface AND uses a PIM daemon
        # (frr's pimd, Cisco `ip pim sparse-mode`). tcpdump on a
        # peer box sees the frames (all-PIM-routers is
        # 01:00:5e:00:00:0d — flood-forwarded by non-snooping
        # switches) but no adjacency forms without a PIM stack on
        # the other side to reply. Neighbor-discovery is Hello-only
        # here; Register/Join/Prune are not implemented.
        _note = QLabel(
            "ℹ <b>Peer requirement.</b> A neighbor adjacency only "
            "forms if the peer has PIM enabled on its receiving "
            "interface (frr <code>pimd</code>, Cisco "
            "<code>ip pim sparse-mode</code>). "
            "<code>tcpdump</code>-only receivers see the Hello but "
            "never reply. Verify via <code>show ip pim neighbor</code> "
            "on the peer."
        )
        _note.setTextFormat(Qt.RichText)
        _note.setWordWrap(True)
        _note.setStyleSheet(
            "background-color: #dbeafe; border: 1px solid #3b82f6; "
            "color: #1e40af; padding: 6px 10px; border-radius: 4px; "
            "font-size: 11px;"
        )
        _outer.addWidget(_snug(_note))
        _form_holder = QWidget()
        f = WideForm(_form_holder)
        _outer.addWidget(_form_holder)
        self._pim_hold_time = QSpinBox()
        self._pim_hold_time.setRange(0, 65535)
        self._pim_hold_time.setValue(105)
        self._pim_hold_time.setToolTip("Recommended: 3.5 × hello interval")
        self._pim_dr_priority = QSpinBox()
        self._pim_dr_priority.setRange(0, 2_000_000_000)
        self._pim_dr_priority.setValue(1)
        self._pim_generation_id = QLineEdit("0xABCDEF01")
        self._pim_generation_id.setPlaceholderText("Hex (0xABCDEF01) or decimal")
        self._pim_generation_id.setToolTip(
            "32-bit Generation ID (RFC 7761 §4.9.5): 0x00000000 to "
            "0xFFFFFFFF. Used by neighbors to detect a router restart "
            "(value should change every time the PIM daemon comes up)."
        )
        # v0.5.269 (L2-C4/C5): blank defaults → server auto-derives
        # from egress iface. RFC 7761 §4.3 requires PIM Hellos to be
        # sourced from the router's interface IP; a hardcoded
        # 10.0.0.20 that isn't on the peer's subnet gets logged as
        # "PIM Hello from non-directly-connected neighbor" and
        # ignored.
        self._pim_src_ip = QLineEdit("")
        self._pim_src_ip.setPlaceholderText(
            "leave blank to auto-derive from interface primary IPv4"
        )
        self._pim_src_mac = QLineEdit("")
        self._pim_src_mac.setPlaceholderText(
            "leave blank to auto-derive from interface MAC"
        )
        self._pim_interval = QDoubleSpinBox()
        self._pim_interval.setRange(1.0, 3600.0)
        self._pim_interval.setValue(30.0)
        self._pim_interval.setSuffix(" s")

        f.addRow("Hold time:", self._pim_hold_time)
        f.addRow("DR priority:", self._pim_dr_priority)
        f.addRow("Generation ID:", self._pim_generation_id)
        f.addRow("Source IP:", self._pim_src_ip)
        f.addRow("Source MAC:", self._pim_src_mac)
        f.addRow("Interval:", self._pim_interval)
        return w

    def _build_bfd_panel(self) -> QWidget:
        w = QGroupBox("BFD parameters (RFC 5880 single-hop async)")
        f = WideForm(w)

        # State combo — most useful day-1 control. Up = peer thinks
        # we're alive (default). Down = simulate us going down. Init/
        # AdminDown are advanced (manual session bring-up / admin
        # disable). Numeric values match the RFC: 0/1/2/3.
        self._bfd_state = QComboBox()
        self._bfd_state.addItem("Up (3)",         3)
        self._bfd_state.addItem("Down (1)",       1)
        self._bfd_state.addItem("Init (2)",       2)
        self._bfd_state.addItem("AdminDown (0)",  0)
        self._bfd_state.setToolTip(
            "Up: the session comes up together with the peer. Down: "
            "simulate us going down. With a Your Discriminator other than "
            "0 the state is sent as it is, whatever the peer says."
        )

        # v0.5.269 (L2-C2/C3/C5): blank defaults → server auto-derives
        # addressing from the egress interface.
        #  * src_ip  → iface primary IPv4 (RFC 5881 §5 peer-verify)
        #  * src_mac → iface MAC (MAC-flap prevention)
        #  * dst_mac → ARP-resolve dst_ip via `ip neigh` + scapy ARP
        # The pre-fix hardcoded 10.0.0.1 / .2 / doc MACs never matched
        # the operator's real interface, so the peer BFD daemon
        # either rejected the frame or the switch dropped it before
        # reaching the peer.
        self._bfd_src_ip = QLineEdit("")
        self._bfd_src_ip.setPlaceholderText(
            "leave blank to auto-derive from interface primary IPv4"
        )
        self._bfd_dst_ip = QLineEdit("10.0.0.2")
        self._bfd_dst_ip.setToolTip(
            "Peer's IP address. Required — the server ARP-resolves "
            "this to a real MAC when Destination MAC is blank."
        )
        self._bfd_src_mac = QLineEdit("")
        self._bfd_src_mac.setPlaceholderText(
            "leave blank to auto-derive from interface MAC"
        )
        self._bfd_dst_mac = QLineEdit("")
        self._bfd_dst_mac.setPlaceholderText(
            "leave blank to ARP-resolve Destination IP on the interface"
        )
        self._bfd_dst_mac.setToolTip(
            "Peer's MAC. Leave blank so the server runs `ip neigh get "
            "<dst_ip>` (falling back to a scapy ARP probe) at session "
            "start — the pre-fix hardcoded 00:11:22:33:44:07 never "
            "matched any real peer, so frames were flood-forwarded "
            "by the switch or dropped by ingress ACLs."
        )

        self._bfd_my_disc = QLineEdit("0x11111111")
        self._bfd_my_disc.setPlaceholderText("Hex (0x…) or decimal — non-zero")
        self._bfd_my_disc.setToolTip(
            "My Discriminator — unique session identifier we choose. "
            "RFC 5880 requires a non-zero value; the peer echoes it back "
            "as 'Your Discriminator' in its replies."
        )
        self._bfd_your_disc = QLineEdit("0x00000000")
        self._bfd_your_disc.setPlaceholderText("Hex or decimal — 0 if peer unknown")
        self._bfd_your_disc.setToolTip(
            "Your Discriminator — the peer's session ID, learned from "
            "its packets. 0 is correct until we hear from the peer."
        )

        self._bfd_detect_mult = QSpinBox()
        self._bfd_detect_mult.setRange(1, 255)
        self._bfd_detect_mult.setValue(3)
        self._bfd_detect_mult.setToolTip(
            "Detection multiplier — peer declares us Down after this "
            "many missed packets. Industry default is 3."
        )

        self._bfd_tx_us = QSpinBox()
        self._bfd_tx_us.setRange(1000, 30_000_000)
        self._bfd_tx_us.setValue(1_000_000)
        self._bfd_tx_us.setSuffix(" µs")
        self._bfd_tx_us.setToolTip("Desired Min TX Interval (µs).")
        self._bfd_rx_us = QSpinBox()
        self._bfd_rx_us.setRange(1000, 30_000_000)
        self._bfd_rx_us.setValue(1_000_000)
        self._bfd_rx_us.setSuffix(" µs")
        self._bfd_rx_us.setToolTip("Required Min RX Interval (µs).")

        # Required Min Echo RX (RFC 5880 §6.8.1) — 0 disables echo
        # function (the common case). Operators only set this when
        # exercising the echo-mode path; default 0 keeps the wire
        # behaviour unchanged.
        self._bfd_echo_rx_us = QSpinBox()
        self._bfd_echo_rx_us.setRange(0, 30_000_000)
        self._bfd_echo_rx_us.setValue(0)
        self._bfd_echo_rx_us.setSuffix(" µs")
        self._bfd_echo_rx_us.setToolTip(
            "Required Min Echo RX Interval (µs). 0 = echo function "
            "disabled (RFC 5880 §6.8.1)."
        )

        # Diagnostic code (RFC 5880 §4.1) — the 5-bit field telling
        # the peer WHY the local session is in its current state. 0
        # (no diagnostic) is the right default while State = Up.
        self._bfd_diag = QComboBox()
        for code, label in (
            (0,  "0 — No Diagnostic"),
            (1,  "1 — Control Detection Time Expired"),
            (2,  "2 — Echo Function Failed"),
            (3,  "3 — Neighbor Signaled Session Down"),
            (4,  "4 — Forwarding Plane Reset"),
            (5,  "5 — Path Down"),
            (6,  "6 — Concatenated Path Down"),
            (7,  "7 — Administratively Down"),
            (8,  "8 — Reverse Concatenated Path Down"),
        ):
            self._bfd_diag.addItem(label, code)
        self._bfd_diag.setToolTip(
            "Diagnostic code reported to the peer (RFC 5880 §4.1). "
            "Leave at 0 while State = Up; useful for exercising peer "
            "behaviour to specific tear-down reasons."
        )

        self._bfd_dst_port = QSpinBox()
        self._bfd_dst_port.setRange(1, 65535)
        self._bfd_dst_port.setValue(3784)
        self._bfd_dst_port.setToolTip(
            "Destination UDP port. 3784 = single-hop async (default), "
            "4784 = multi-hop, 3785 = echo."
        )

        self._bfd_interval = QDoubleSpinBox()
        self._bfd_interval.setRange(0.05, 60.0)
        self._bfd_interval.setSingleStep(0.1)
        self._bfd_interval.setValue(1.0)
        self._bfd_interval.setSuffix(" s")
        self._bfd_interval.setToolTip(
            "Send-cadence in seconds (independent of the µs intervals "
            "above, which only describe BFD timing intent to the peer)."
        )

        f.addRow("State:", self._bfd_state)
        f.addRow("Source IP:", self._bfd_src_ip)
        f.addRow("Destination IP:", self._bfd_dst_ip)
        f.addRow("Source MAC:", self._bfd_src_mac)
        f.addRow("Destination MAC:", self._bfd_dst_mac)
        f.addRow("My Discriminator:", self._bfd_my_disc)
        f.addRow("Your Discriminator:", self._bfd_your_disc)
        f.addRow("Detect Mult:", self._bfd_detect_mult)
        f.addRow("Diagnostic:", self._bfd_diag)
        f.addRow("Desired Min TX:", self._bfd_tx_us)
        f.addRow("Required Min RX:", self._bfd_rx_us)
        f.addRow("Required Min Echo RX:", self._bfd_echo_rx_us)
        f.addRow("Dst UDP port:", self._bfd_dst_port)
        f.addRow("Send interval:", self._bfd_interval)
        return w

    # ------------------------------------------------------------------
    def _on_accept(self):
        proto = self._proto_combo.currentData()
        ports = self.chosen_ports()
        if not ports:
            QMessageBox.warning(self, "No port", "Choose at least one port.")
            return
        iface = ports[0]

        body: Dict[str, Any] = {"iface": iface}
        # v0.5.271 (L2-E1): scale count. Only include when > 1 so
        # pre-v0.5.271 servers (which ignore the field) don't see
        # a spurious count=1 in the request body.
        _scale = int(self._scale_count_spin.value())
        if _scale > 1:
            body["count"] = _scale
        if len(ports) > 1:
            # No "iface" then: a server that knows only that field would
            # start on one port and say nothing about the others.
            del body["iface"]
            body["ifaces"] = ports
            body["per_port"] = self._per_port_combo.currentData()
        duration = self._duration_spin.value()
        if duration > 0:
            body["duration_s"] = duration
        # Inline 802.1Q tag (applies to every protocol). 0 = untagged →
        # don't send the field so the server default (untagged) applies.
        # When Outer VLAN ID > 0 too, the frame is 802.1ad (QinQ) with
        # the inner being the field above and the outer being added.
        vlan_id = self._vlan_id_spin.value()
        outer_vlan_id = self._outer_vlan_id_spin.value()
        if outer_vlan_id > 0 and vlan_id == 0:
            QMessageBox.warning(
                self, "QinQ requires inner tag",
                "You set an Outer VLAN ID but left VLAN ID at 0. 802.1ad "
                "QinQ frames must carry both an inner (C-VLAN) and an "
                "outer (S-VLAN) tag. Set VLAN ID > 0, or clear Outer "
                "VLAN ID for a single-tagged frame."
            )
            return
        if vlan_id > 0:
            body["vlan_id"] = vlan_id
            body["vlan_pcp"] = self._vlan_pcp_spin.value()
        if outer_vlan_id > 0:
            body["outer_vlan_id"] = outer_vlan_id
            body["outer_vlan_pcp"] = self._outer_vlan_pcp_spin.value()

        # v0.2.81: pre-flight MAC / IP validation. Catches typos at
        # submit time instead of letting scapy fail deep in the
        # session-launcher and surface as opaque "invalid MAC" /
        # "invalid IP" in the Last Error column.
        def _reject(reason: str) -> None:
            QMessageBox.warning(self, "Invalid input", reason)

        if proto == "lacp":
            mac = self._lacp_system_mac.text().strip()
            # v0.5.269 (L2-C7): blank System MAC = server auto-derives
            # from interface MAC; only validate when the operator
            # typed something.
            if mac:
                err = _validate_mac(mac)
                if err:
                    _reject(f"System MAC: {err}")
                    return
            body.update({
                "system_mac": mac,
                "system_priority": self._lacp_system_priority.value(),
                "key": self._lacp_key.value(),
                "port_priority": self._lacp_port_priority.value(),
                "port_number": self._lacp_port_number.value(),
                "state": self._lacp_state.value(),
                "join": self._lacp_join.isChecked(),
                "fast": self._lacp_fast.isChecked(),
            })
        elif proto == "lldp":
            src_mac = self._lldp_src_mac.text().strip()
            # v0.5.268 (L2-B5): blank Source MAC means "server
            # derives from interface MAC" — same pattern the
            # v0.5.252 audit applied to the VRRP dialog. Only
            # run _validate_mac when the operator actually typed
            # a MAC. The server's `start_lldp` handler treats
            # missing/empty src_mac as auto-derive.
            if src_mac:
                err = _validate_mac(src_mac)
                if err:
                    _reject(f"Source MAC: {err}")
                    return
            body.update({
                # None: the server takes its own name
                "chassis_id": self._lldp_chassis_id.text().strip() or None,
                "port_id": self._lldp_port_id.text().strip(),
                "system_name": self._lldp_system_name.text().strip() or None,
                "system_description": self._lldp_system_description.text().strip(),
                "ttl_s": self._lldp_ttl.value(),
                "interval_s": self._lldp_interval.value(),
                "src_mac": src_mac,
            })
        elif proto == "vrrp":
            vips = [
                v.strip() for v in self._vrrp_virtual_ips.text().split(",")
                if v.strip()
            ]
            if not vips:
                QMessageBox.warning(
                    self, "Missing field",
                    "At least one virtual IP is required."
                )
                return
            family = self._vrrp_family.currentData()
            ip_family = "v6" if family == "ipv6" else "v4"
            # v0.2.81 #2: VRRPv2 is IPv4-only per RFC 3768; the
            # backend silently reverts to v3 on IPv6 VIPs, which
            # surprises operators. Reject the mismatch up-front.
            version = self._vrrp_version.currentData()
            if version == 2:
                for vip in vips:
                    if ":" in vip:  # cheap pre-check; full validate below
                        _reject(
                            "VRRPv2 is IPv4-only per RFC 3768. Switch "
                            "to VRRPv3 (RFC 5798) if you need IPv6 "
                            "virtual IPs, or use IPv4 addresses."
                        )
                        return
            for vip in vips:
                err = _validate_ip(vip, family=ip_family)
                if err:
                    _reject(f"Virtual IP: {err}")
                    return
            src_ip = self._vrrp_src_ip.text().strip()
            # v0.5.269 (L2-C4): blank Source IP = server auto-derives
            # from iface primary IPv4; only validate when set.
            if src_ip:
                err = _validate_ip(src_ip, family=ip_family)
                if err:
                    _reject(f"Source IP: {err}")
                    return
            # v0.5.252 (audit L2-2): blank Source MAC is the documented
            # auto-derive path (placeholder + tooltip both say "leave
            # blank to use RFC 5798 00:00:5e:00:01:<vrid>"), so only
            # validate when the operator actually typed a MAC.
            # start_vrrp treats src_mac=None → _vrrp_virtual_mac(vrid,
            # family) which is what the docstring promises.
            src_mac = self._vrrp_src_mac.text().strip()
            if src_mac:
                err = _validate_mac(src_mac)
                if err:
                    _reject(f"Source MAC: {err}")
                    return
            body.update({
                "version": version,
                "family": family,
                "vrid": self._vrrp_vrid.value(),
                "priority": self._vrrp_priority.value(),
                "virtual_ips": vips,
                "src_ip": src_ip,
                "src_mac": src_mac,
                "interval_s": self._vrrp_interval.value(),
                # v0.2.83: VRRPv2 auth — backend silently ignores when
                # version=3 so it's safe to always include.
                "auth_type": self._vrrp_auth_type.currentData(),
                "auth_data": self._vrrp_auth_data.text(),
            })
        elif proto == "igmp":
            group = self._igmp_group.text().strip()
            # 0.0.0.0 is valid for IGMPv2 General Query — allow it.
            if group != "0.0.0.0":
                err = _validate_ip(group, family="v4")
                if err:
                    _reject(f"Group: {err}")
                    return
            # v0.5.269 (L2-C4/C5): blank = server auto-derives from
            # egress iface; only validate when set.
            src_ip = self._igmp_src_ip.text().strip()
            if src_ip:
                err = _validate_ip(src_ip, family="v4")
                if err:
                    _reject(f"Source IP: {err}")
                    return
            src_mac = self._igmp_src_mac.text().strip()
            if src_mac:
                err = _validate_mac(src_mac)
                if err:
                    _reject(f"Source MAC: {err}")
                    return
            body.update({
                "version": self._igmp_version.currentData(),
                "group": group,
                "src_ip": src_ip,
                "src_mac": src_mac,
                "interval_s": self._igmp_interval.value(),
            })
            tc = self._igmp_type_code.text().strip()
            if tc:
                try:
                    body["type_code"] = int(tc, 0)
                except ValueError:
                    QMessageBox.warning(
                        self, "Invalid input",
                        f"Type code {tc!r} is not a valid integer."
                    )
                    return
        elif proto == "pim":
            try:
                gen_id = int(self._pim_generation_id.text().strip(), 0)
            except ValueError:
                QMessageBox.warning(
                    self, "Invalid input",
                    f"Generation ID must be hex (0x...) or decimal."
                )
                return
            # v0.2.81 #3: PIM generation_id is a 32-bit field per
            # RFC 7761 §4.9.5; reject out-of-range values up-front
            # instead of letting scapy truncate silently.
            if gen_id < 0 or gen_id > 0xFFFFFFFF:
                _reject(
                    f"Generation ID {gen_id:#x} is out of range. RFC "
                    f"7761 §4.9.5 defines it as a 32-bit field "
                    f"(0x00000000 to 0xFFFFFFFF)."
                )
                return
            # v0.5.269 (L2-C4/C5): blank = server auto-derives from
            # egress iface; only validate when set.
            src_ip = self._pim_src_ip.text().strip()
            if src_ip:
                err = _validate_ip(src_ip, family="v4")
                if err:
                    _reject(f"Source IP: {err}")
                    return
            src_mac = self._pim_src_mac.text().strip()
            if src_mac:
                err = _validate_mac(src_mac)
                if err:
                    _reject(f"Source MAC: {err}")
                    return
            body.update({
                "hold_time": self._pim_hold_time.value(),
                "dr_priority": self._pim_dr_priority.value(),
                "generation_id": gen_id,
                "src_ip": src_ip,
                "src_mac": src_mac,
                "interval_s": self._pim_interval.value(),
            })
        elif proto == "bfd":
            # Parse discriminator fields the same way generation_id does
            # — accept hex (0xABCDEF01) or decimal. RFC 5880 requires
            # My Discriminator to be non-zero; reject "0" up front rather
            # than letting the factory ship a bogus session id.
            def _parse_disc(field_text, label):
                try:
                    return int(field_text.strip(), 0)
                except ValueError:
                    QMessageBox.warning(
                        self, "Invalid input",
                        f"{label} must be hex (0x...) or decimal."
                    )
                    return None
            my_disc = _parse_disc(self._bfd_my_disc.text(), "My Discriminator")
            if my_disc is None:
                return
            if my_disc == 0:
                QMessageBox.warning(
                    self, "Invalid input",
                    "My Discriminator must be non-zero (RFC 5880 §6.8.1)."
                )
                return
            your_disc = _parse_disc(self._bfd_your_disc.text(), "Your Discriminator")
            if your_disc is None:
                return
            # v0.2.81: validate the 4 BFD address fields. "any"
            # family — both v4 and v6 are valid for single-hop BFD;
            # the BFD code paths support both.
            # v0.5.269 (L2-C2/C3/C5): blank fields are the documented
            # auto-derive signal (server pulls src_ip/src_mac from
            # the iface and ARP-resolves dst_mac from dst_ip). Only
            # validate what the operator actually typed. dst_ip is
            # still required because that's the peer address we
            # cannot infer.
            src_ip = self._bfd_src_ip.text().strip()
            if src_ip:
                err = _validate_ip(src_ip)
                if err:
                    _reject(f"Source IP: {err}")
                    return
            dst_ip = self._bfd_dst_ip.text().strip()
            err = _validate_ip(dst_ip)
            if err:
                _reject(f"Destination IP: {err}")
                return
            src_mac = self._bfd_src_mac.text().strip()
            if src_mac:
                err = _validate_mac(src_mac)
                if err:
                    _reject(f"Source MAC: {err}")
                    return
            dst_mac = self._bfd_dst_mac.text().strip()
            if dst_mac:
                err = _validate_mac(dst_mac)
                if err:
                    _reject(f"Destination MAC: {err}")
                    return
            body.update({
                "state":                    self._bfd_state.currentData(),
                "src_ip":                   src_ip,
                "dst_ip":                   dst_ip,
                "src_mac":                  src_mac,
                "dst_mac":                  dst_mac,
                "my_discriminator":         my_disc,
                "your_discriminator":       your_disc,
                "detect_mult":              self._bfd_detect_mult.value(),
                "diag":                     self._bfd_diag.currentData(),
                "desired_min_tx_us":        self._bfd_tx_us.value(),
                "required_min_rx_us":       self._bfd_rx_us.value(),
                "required_min_echo_rx_us":  self._bfd_echo_rx_us.value(),
                "dst_udp_port":             self._bfd_dst_port.value(),
                "interval_s":               self._bfd_interval.value(),
            })

        self._payload = {"protocol": proto, "body": body}
        # v0.2.84: when in preview mode, leave the dialog open so the
        # operator can adjust + re-preview without re-typing everything.
        # _on_preview flips the flag, calls _on_accept, then reads
        # self._payload and builds the preview frame.
        if not getattr(self, "_preview_mode", False):
            self.accept()

    # ------------------------------------------------------------------
    def _on_preview(self):
        """v0.2.84: build the first frame this config would emit and
        show scapy summary + hex dump in a modal — without sending
        anything or closing the Start dialog."""
        self._preview_mode = True
        self._payload = None
        try:
            self._on_accept()  # runs every validation
        finally:
            self._preview_mode = False
        p = self._payload
        if not p:
            return  # validation rejected; the warning was shown
        try:
            from utils.l2_protocols import build_preview_frame
            frame = build_preview_frame(p["protocol"], self._preview_body(p))
        except Exception as exc:
            QMessageBox.warning(
                self, "Preview failed",
                f"Couldn't build the preview frame:\n\n{exc}",
            )
            return
        if frame is None:
            QMessageBox.warning(
                self, "Preview unavailable",
                f"Preview isn't wired up for protocol "
                f"{p['protocol']!r} yet.",
            )
            return
        self._show_preview_modal(p["protocol"], frame)

    def _preview_body(self, payload) -> Dict[str, Any]:
        """The request as the first port will send it: the server fills in
        the port's MAC and name where the dialog has none."""
        body = dict(payload["body"])
        first = self.chosen_ports()[0]
        mac = (self._ports.get(first) or {}).get("mac") or ""
        field = {"lacp": "system_mac", "lldp": "src_mac", "igmp": "src_mac",
                 "pim": "src_mac", "bfd": "src_mac"}.get(payload["protocol"])
        if field and mac and not body.get(field):
            body[field] = mac
        if payload["protocol"] == "lldp" and not body.get("port_id"):
            body["port_id"] = first
        return body

    def _show_preview_modal(self, protocol, frame):
        """Render the preview frame's summary + hex dump in a modal.
        scapy.summary() gives the human-readable layer chain; hex
        dump on the raw bytes shows the wire-level result. v0.2.84."""
        try:
            raw = bytes(frame)
            summary = frame.summary()
        except Exception as exc:
            QMessageBox.warning(
                self, "Preview failed",
                f"Couldn't serialise the frame:\n\n{exc}",
            )
            return
        # Format hex dump in "offset  hex  ascii" rows — same shape
        # tcpdump -X produces, easy on the eye.
        hex_lines = []
        for off in range(0, len(raw), 16):
            chunk = raw[off:off + 16]
            hex_part = " ".join(f"{b:02x}" for b in chunk).ljust(48)
            ascii_part = "".join(
                chr(b) if 0x20 <= b < 0x7f else "." for b in chunk
            )
            hex_lines.append(f"{off:04x}  {hex_part}  {ascii_part}")
        hex_block = "\n".join(hex_lines)
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Preview — {protocol.upper()} frame")
        dlg.resize(640, 460)
        outer = QVBoxLayout(dlg)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(8)
        hint = QLabel(
            f"<b>Summary:</b> {summary}<br>"
            f"<span style='color:#6b7280;'>Total: {len(raw)} bytes</span>"
        )
        hint.setTextFormat(Qt.RichText)
        hint.setWordWrap(True)
        outer.addWidget(hint)
        mono = QFont("Menlo")
        mono.setStyleHint(QFont.Monospace)
        mono.setPointSize(11)
        from PyQt5.QtWidgets import QTextEdit
        te = QTextEdit()
        te.setReadOnly(True)
        te.setFont(mono)
        te.setPlainText(hex_block)
        outer.addWidget(te, 1)
        close_row = QHBoxLayout()
        close_row.addStretch(1)
        close_btn = QPushButton("Close")
        close_btn.setDefault(True)
        close_btn.clicked.connect(dlg.accept)
        close_row.addWidget(close_btn)
        outer.addLayout(close_row)
        dlg.exec_()

    def accepted_payload(self) -> Optional[Dict[str, Any]]:
        return self._payload


# ====================================================================
# Main tab
# ====================================================================


class L2EmulationTab(QWidget):
    """L2 frame generator + multicast session manager.

    Exposes the `/api/l2/*` REST surface as a GUI: pick a protocol →
    configure → Start; live session table below shows every running
    emitter and lets you Stop them. Refresh runs on a 3-second timer.
    """

    POLL_INTERVAL_MS = 3000
    # Glance first: what runs where, then who is at the other end, then the
    # counters. Some start hidden (right-click the header to show them).
    COLUMNS = [
        "Status", "Protocol", "Interface", "VLAN",
        "Peer device", "Peer port", "Peer state",
        "TX", "RX", "Failed", "Bytes TX", "Uptime",
        "Session ID", "Last Error", "",  # blank header for the button
    ]
    (COL_STATUS, COL_PROTO, COL_IFACE, COL_VLAN,
     COL_PEER, COL_PEER_PORT, COL_PEER_STATE,
     COL_FRAMES, COL_FRAMES_RX, COL_FAILED, COL_BYTES, COL_UPTIME,
     COL_SID, COL_ERR, COL_ACTION) = range(15)

    # Columns that get as wide as their texts while there is room for it, in
    # the order in which they get it, and how wide at most.
    _TEXT_COLS = {COL_VLAN: 140, COL_IFACE: 200, COL_PEER_PORT: 200,
                  COL_PEER: 420}
    _STRETCH_MIN = 170              # what stays for "Peer state", "Last Error"

    # Per-protocol accent colour for the badge text.
    _PROTO_COLORS = {
        "lacp": "#7c3aed",   # violet
        "lldp": "#0891b2",   # cyan
        "vrrp": "#ca8a04",   # amber
        "igmp": "#2563eb",   # blue
        "pim":  "#db2777",   # pink
        "bfd":  "#059669",   # emerald — distinct from running/stopped greens
        "cdp":  "#0891b2",
    }

    # Interfaces of containers and tunnels. Offered in the dialog only when
    # chosen in the tree: a Kubernetes host has dozens.
    _CONTAINER_PORTS = ("cali", "cilium", "lxc", "flannel", "cni", "tunl",
                        "nodelocaldns", "kube-ipvs", "ifb", "dummy")

    def __init__(self, parent_window):
        super().__init__(parent_window)
        self._parent_window = parent_window
        self._fetch_worker: Optional[QThread] = None
        self._sessions_cache: List[Dict[str, Any]] = []
        # The last answer of /api/l2/peers; None while it is not known.
        self._peers_cache: Optional[Dict[str, Any]] = None
        # What that server said about its ports. Kept when "Find peers" is
        # off: it tells which port must not be ticked by "All".
        self._port_facts: Dict[str, Dict[str, Any]] = {}
        self._management_known = False
        # {session ID: (its last peer's name, when it was heard)}. The server
        # forgets a lost peer after two minutes.
        self._last_peer: Dict[str, tuple] = {}
        self._peers_missed = 0          # failed questions for them in a row
        self._fetch_url = ""            # the server of the fetch under way
        self._shown_url = ""            # the server whose rows are shown
        self._rows: List[Dict[str, Any]] = []   # what each table row is
        self._notice_until = 0.0
        # Flipped to True when the server returns 404 for /api/l2/*.
        # Slows the poll timer and intercepts Start clicks. Flipped
        # back automatically when the server starts responding again.
        self._unsupported: bool = False
        self._unsupported_reason: str = ""

        outer = QVBoxLayout(self)
        # Tight chrome to match the Devices tab — action bar + table read
        # as one panel. No big banner: the QTabWidget tab label already
        # says "L2 Emulation".
        outer.setContentsMargins(2, 2, 2, 2)
        outer.setSpacing(0)

        # ── Action bar ────────────────────────────────────────────────
        # Light-grey strip with the controls, mirroring devices_tab's
        # action_bar. Sits directly on top of the table (bottom border
        # only) so the two read as a single panel.
        action_bar = QFrame()
        # By name: a label is a QFrame too, and drew the border around the
        # empty status line.
        action_bar.setObjectName("l2ActionBar")
        action_bar.setStyleSheet(
            "#l2ActionBar { background-color: #f3f4f6; "
            "border: 1px solid #e5e7eb; border-bottom: none; }"
        )
        bar = QHBoxLayout(action_bar)
        bar.setContentsMargins(6, 0, 6, 0)
        bar.setSpacing(6)

        _BTN_H = 24
        self._start_btn = QPushButton("Start emulation…")
        self._start_btn.setCursor(Qt.PointingHandCursor)
        self._start_btn.setFixedHeight(_BTN_H)
        self._start_btn.setStyleSheet(
            "QPushButton { background-color: #16a34a; color: white; "
            "font-weight: 600; padding: 0 14px; border-radius: 5px; } "
            "QPushButton:hover { background-color: #15803d; }"
        )
        self._start_btn.clicked.connect(lambda: self._on_start_clicked())
        bar.addWidget(self._start_btn)

        # Neutral / danger buttons share a consistent flat style.
        _neutral_css = (
            "QPushButton { background-color: #ffffff; color: #334155; "
            "border: 1px solid #cbd5e1; padding: 0 12px; border-radius: 5px; } "
            "QPushButton:hover { background-color: #f1f5f9; border-color: #94a3b8; } "
            "QPushButton:disabled { color: #cbd5e1; border-color: #e5e7eb; }"
        )
        _danger_css = (
            "QPushButton { background-color: #ffffff; color: #b91c1c; "
            "border: 1px solid #fca5a5; padding: 0 12px; border-radius: 5px; } "
            "QPushButton:hover { background-color: #fef2f2; }"
        )

        self._stop_btn = QPushButton("Stop selected")
        self._stop_btn.setCursor(Qt.PointingHandCursor)
        self._stop_btn.setFixedHeight(_BTN_H)
        self._stop_btn.setStyleSheet(_neutral_css)
        self._stop_btn.clicked.connect(self._on_stop_selected)
        bar.addWidget(self._stop_btn)

        self._stop_all_btn = QPushButton("Stop all")
        self._stop_all_btn.setCursor(Qt.PointingHandCursor)
        self._stop_all_btn.setFixedHeight(_BTN_H)
        self._stop_all_btn.setStyleSheet(_danger_css)
        self._stop_all_btn.setToolTip(
            "Stop every L2 emulation session on this server."
        )
        self._stop_all_btn.clicked.connect(self._on_stop_all)
        bar.addWidget(self._stop_all_btn)

        self._refresh_btn = QPushButton("Refresh")
        self._refresh_btn.setCursor(Qt.PointingHandCursor)
        self._refresh_btn.setFixedHeight(_BTN_H)
        self._refresh_btn.setStyleSheet(_neutral_css)
        self._refresh_btn.clicked.connect(self.refresh)
        bar.addWidget(self._refresh_btn)

        self._find_box = QCheckBox("Find peers")
        self._find_box.setChecked(True)
        self._find_box.setStyleSheet("color: #334155;")  # the line is light
        self._find_box.setToolTip(
            "The server listens on its network cards and on every port with "
            "an emulation, and the table shows the devices it hears: LLDP, "
            "LACP, VRRP, IGMP, PIM and BFD. It only listens; nothing is sent."
        )
        self._find_box.toggled.connect(self._on_find_toggled)
        bar.addWidget(self._find_box)

        # Status / notice line — transient errors and unsupported-server
        # notices land here. Sits between the buttons and the chip.
        self._info_label = StatusLine()
        self._info_label.setStyleSheet("color: #6b7280; font-size: 11px;")
        self._info_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        bar.addStretch(0)       # what the line and the filter do not need
        bar.addWidget(self._info_label)

        # v0.2.84: filter box — substring-match on protocol / iface /
        # session_id (case-insensitive). Empty filter shows all. Useful
        # once an operator has more than ~10 sessions running.
        self._filter_edit = QLineEdit()
        self._filter_edit.setPlaceholderText("Filter: protocol, port, peer…")
        self._filter_edit.setFixedHeight(_BTN_H)
        self._filter_edit.setMinimumWidth(120)
        self._filter_edit.setMaximumWidth(220)
        self._filter_edit.setStyleSheet(
            "QLineEdit { border: 1px solid #cbd5e1; border-radius: 4px; "
            "padding: 2px 6px; }"
        )
        self._filter_edit.setToolTip(
            "Shows the rows that contain this text: protocol, interface, "
            "VLAN, status, session ID, and the peer's name, port, state, "
            "address or MAC."
        )
        self._filter_edit.textChanged.connect(self._apply_session_filter)
        self._filter_edit.setSizePolicy(QSizePolicy.Expanding,
                                        QSizePolicy.Fixed)
        bar.addWidget(self._filter_edit, 1)

        # Live count chip — running / total. Updated each poll.
        self._count_chip = QLabel("—")
        self._count_chip.setAlignment(Qt.AlignCenter)
        self._set_count_chip(0, 0)
        bar.addWidget(self._count_chip)

        add_line(outer, action_bar)

        # ── Session table ─────────────────────────────────────────────
        # Rich cell content (status pill, protocol badge, formatted
        # counters) is applied per-item in _render_sessions.
        self._table = QTableWidget(0, len(self.COLUMNS))
        self._table.setHorizontalHeaderLabels(self.COLUMNS)
        self._table.setEditTriggers(QTableWidget.NoEditTriggers)
        self._table.setSelectionBehavior(QTableWidget.SelectRows)
        self._table.setSelectionMode(QTableWidget.ExtendedSelection)
        set_table_look(self._table)
        self._table.verticalHeader().hide()     # the row numbers say nothing
        # Wrapped, a name was cut at its first hyphen: "tor-…".
        self._table.setWordWrap(False)
        self._table.setAlternatingRowColors(True)
        head = self._table.horizontalHeader()
        # What these need depends on the size of the text; the rest is for
        # "Peer state".
        need = self.fontMetrics().horizontalAdvance
        for col, width in (
            (self.COL_STATUS, min(92, need("● Running") + 14)),
            (self.COL_PROTO, 68),
            (self.COL_IFACE, 112), (self.COL_VLAN, 70),
            (self.COL_PEER, 150), (self.COL_PEER_PORT, 96),
            (self.COL_FRAMES, 76), (self.COL_FRAMES_RX, 76),
            (self.COL_FAILED, 60), (self.COL_BYTES, 84),
            (self.COL_UPTIME, min(80, need("99h 59m") + 14)),
            (self.COL_SID, 132),
            (self.COL_ACTION, 84),
        ):
            # The name of a column fits in it on every system.
            self._table.setColumnWidth(col, max(
                width, head.sectionSizeHint(col) if self.COLUMNS[col] else 0))
        self._widths = {col: self._table.columnWidth(col)
                        for col in self._TEXT_COLS}
        self._sized: set = set()        # columns the user has made wider
        self._fitting = True
        head.sectionResized.connect(self._on_section_resized)
        # The two texts share the spare width. The last section had it
        # before, and the Stop button stretched across half the table.
        head.setStretchLastSection(False)
        head.setSectionResizeMode(self.COL_PEER_STATE, QHeaderView.Stretch)
        head.setSectionResizeMode(self.COL_ERR, QHeaderView.Stretch)
        head.setMinimumSectionSize(48)
        head.setSectionResizeMode(self.COL_ACTION, QHeaderView.Fixed)
        # Columns the user switched on or off in the header's menu.
        self._columns_set: Dict[int, bool] = {}
        for col in (self.COL_SID, self.COL_BYTES, self.COL_FAILED):
            self._table.setColumnHidden(col, True)
        self._fitting = False
        for col, tip in ((self.COL_FRAMES, "Frames sent"),
                         (self.COL_FRAMES_RX, "Frames heard from the peer")):
            self._table.horizontalHeaderItem(col).setToolTip(tip)
        head.setContextMenuPolicy(Qt.CustomContextMenu)
        head.customContextMenuRequested.connect(self._on_header_menu)
        # v0.2.84: header-click sort considered but skipped — Qt
        # reorders items on sort but NOT the cellWidget-based per-row
        # Stop buttons, so a click after sort fires the wrong stream's
        # Stop. The filter QLineEdit covers the "find a specific
        # session" case well enough for the ~5-running typical load.
        # Right-align the numeric-column headers so they sit over their
        # right-aligned values.
        for col in (self.COL_FRAMES, self.COL_FRAMES_RX, self.COL_FAILED,
                    self.COL_BYTES, self.COL_UPTIME):
            hi = self._table.horizontalHeaderItem(col)
            if hi is not None:
                hi.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
        # The permission note that used to be a footer row now lives as a
        # tooltip on the table — keeps the chrome to just the action bar.
        self._table.setToolTip(
            "L2 frame generators need CAP_NET_RAW on Linux or root on macOS. "
            "If you see PermissionError in Last Error, the worker stopped — "
            "fix the server-side permissions and retry."
        )
        self._table.setContextMenuPolicy(Qt.CustomContextMenu)
        self._table.customContextMenuRequested.connect(self._on_row_menu)
        self._table.cellDoubleClicked.connect(
            lambda row, _col: self._show_details(row))
        self._table.itemSelectionChanged.connect(self._update_buttons)
        self._table.installEventFilter(self)
        outer.addWidget(self._table, 1)
        self._empty = FilterOverlay(self._table, self._empty_text())
        self._update_buttons()

        # Auto-refresh timer — light, just polls /api/l2/sessions.
        self._timer = QTimer()
        self._timer.setInterval(self.POLL_INTERVAL_MS)
        self._timer.timeout.connect(self.refresh)
        self._timer.start()

        # First refresh after a short delay so the main window is up
        # before we hit the server.
        QTimer.singleShot(300, self.refresh)

    # ------------------------------------------------------------------
    def _get_server_url(self) -> Optional[str]:
        return chosen_server(self._parent_window)

    def _auth_headers(self) -> Dict[str, str]:
        tok = os.environ.get("NETGEN_AUTH_TOKEN", "").strip()
        return {"Authorization": f"Bearer {tok}"} if tok else {}

    # ------------------------------------------------------------------
    def refresh(self):
        """Pull /api/l2/sessions and re-render the table."""
        url = self._get_server_url()
        if not url:
            self._show_no_server()
            return
        # Don't stack fetches.
        try:
            if self._fetch_worker is not None and self._fetch_worker.isRunning():
                return
        except RuntimeError:
            self._fetch_worker = None

        # Peers only while somebody looks: asking keeps the server listening.
        find = self._find_box.isChecked() and self.isVisible()
        worker = _JsonFetchWorker(
            f"{url}/api/l2/sessions", timeout_s=3.0,
            peers_url=f"{url}/api/l2/peers" if find else "")
        self._fetch_url = url
        # Pin a process-global strong ref so the worker survives the
        # QThread teardown race (PyQt5 5.15.11 + Python 3.14). See
        # utils/qthread_keepalive.py. NB: the QThread.start monkeypatch
        # installed at client launch also does this, but call it
        # explicitly so the L2 tab is safe even when launched stand-alone.
        try:
            from utils.qthread_keepalive import keep
            keep(worker)
        except Exception:
            pass
        worker.finished_ok.connect(self._on_refresh_ok)
        worker.failed.connect(self._on_refresh_failed)
        worker.finished.connect(self._on_worker_finished)
        self._fetch_worker = worker
        worker.start()

    def _show_no_server(self) -> None:
        if self._shown_url:
            # The rows are those of a server that is not chosen any more.
            self._show_server("")
            self._sessions_cache = []
            self._render_sessions([])
            self._exit_unsupported_mode()
        self._set_count_chip(0, 0)
        text = no_server_text(self._parent_window)
        self._info_label.setStyleSheet("color: #6b7280; font-size: 11px;")
        self._info_label.setText(text)
        self._empty.set_message(text)

    def _on_worker_finished(self):
        # Just clear the guard so the next refresh can spawn. Do NOT call
        # worker.deleteLater() here — `finished` fires the instant run()
        # returns, while Qt's internal QThreadPrivate teardown is still
        # settling. deleteLater() at that point destroys the C++ QThread
        # mid-teardown → "QThread: Destroyed while thread is still
        # running" → SIGABRT (confirmed culprit of the client's
        # startup crash on PyQt5 5.15.11 + Python 3.14). Lifetime is now
        # owned by the global keepalive registry, which trims workers
        # only after they've been finished >30s — long past the race.
        self._fetch_worker = None

    def _on_refresh_ok(self, payload, _code: int):
        if self._fetch_url and self._fetch_url != self._get_server_url():
            # Another server was chosen while this one answered.
            QTimer.singleShot(0, self.refresh)
            return
        sessions = (payload or {}).get("sessions") or []
        self._show_server(self._fetch_url)
        if "peers" in (payload or {}):
            # A single failed question does not empty the table.
            self._peers_missed = (0 if payload["peers"]
                                  else self._peers_missed + 1)
            if payload["peers"]:
                self._peers_cache = payload["peers"]
                self._remember_peers(sessions)
            elif self._peers_missed >= 3:
                self._peers_cache = {"reason": "The peers are not known: the "
                                     "server does not answer that question."}
            if (self._peers_cache or {}).get("ports"):
                self._port_facts = {
                    f.get("iface"): f for f in self._peers_cache["ports"]}
                self._management_known = bool(
                    self._peers_cache.get("management_known"))
        elif not self._find_box.isChecked():
            self._peers_cache = None
        self._sessions_cache = sessions
        self._render_sessions(sessions)
        running = sum(1 for s in sessions if s.get("running"))
        self._set_count_chip(running, len(sessions), sum(
            not p.get("lost") for p in self._peers()))
        # Clear any stale error/notice now that the server is healthy.
        if time.monotonic() >= self._notice_until:
            self._info_label.setText("")
            self._info_label.setStyleSheet("color: #6b7280; font-size: 11px;")
        self._find_box.setEnabled(True)
        missing = bool((self._peers_cache or {}).get("missing"))
        reason = (self._peers_cache or {}).get("reason") or ""
        if (missing or reason) and not self._info_label.text():
            self._info_label.setText(
                "This server can't find peers yet: upgrade it." if missing
                else reason)
        self._empty.set_message(self._empty_text())
        # If a previous 404 had us in degraded mode, restore the full
        # poll cadence and re-enable Start.
        self._exit_unsupported_mode()

    def _show_server(self, url: str) -> bool:
        """The table is about this server from now on. True if it was about
        another one; what is known of that one goes."""
        if self._shown_url == url:
            return False
        self._shown_url = url
        self._peers_cache = None
        self._port_facts, self._management_known = {}, False
        self._last_peer, self._peers_missed = {}, 0
        return True

    def _rows_url(self) -> Optional[str]:
        """The server whose rows are shown. After a click on another server
        in the tree that is not the chosen one until its answer is there."""
        return self._shown_url or self._get_server_url()

    def _remember_peers(self, sessions) -> None:
        now, last = time.monotonic(), {}
        for row in self._rows_for(sessions):
            sid = row["sid"]
            if sid and row["peers"]:
                p = row["peers"][0]
                last[sid] = (p.get("name") or p.get("address") or "a device",
                             now - float(p.get("age_s") or 0))
            elif sid in self._last_peer:
                last[sid] = self._last_peer[sid]
        self._last_peer = last

    def _peers(self) -> List[Dict[str, Any]]:
        return (self._peers_cache or {}).get("peers") or []

    def _empty_text(self) -> str:
        text = "No L2 emulation is running."
        cache = self._peers_cache or {}
        if (not self._find_box.isChecked() or cache.get("missing")
                or cache.get("reason")):
            return text + "\nClick Start emulation… to begin."
        if cache:
            text = ("No L2 emulation is running, and no device has been "
                    "heard on the ports yet.")
        return (text + "\nClick Start emulation… to begin. Devices show up "
                "by themselves, with LLDP within about 30 seconds.")

    def _notice(self, text: str) -> None:
        """A line in the bar that the next refreshes leave alone."""
        self._notice_until = time.monotonic() + 8.0
        self._info_label.setStyleSheet("color: #166534; font-size: 11px;")
        self._info_label.setText(text)

    def showEvent(self, event):
        super().showEvent(event)
        # The peers were not asked for while the tab was hidden.
        QTimer.singleShot(0, self.refresh)

    def _on_find_toggled(self, on: bool) -> None:
        if not on:
            self._peers_cache = None
            self._render_sessions(self._sessions_cache)
        self._empty.set_message(self._empty_text())
        self.refresh()

    def _set_count_chip(self, running: int, total: int, peers: int = 0):
        """Render the header status chip: green when something's running,
        slate when idle. Reads at a glance — 'N running · M total'."""
        if running > 0:
            bg, fg, dot = "#dcfce7", "#166534", "#16a34a"
        elif total > 0:
            bg, fg, dot = "#f1f5f9", "#475569", "#94a3b8"
        else:
            bg, fg, dot = "#f1f5f9", "#94a3b8", "#cbd5e1"
        self._count_chip.setText(
            f"<span style='color:{dot};'>●</span> "
            f"<b>{running}</b> running · {total} total"
            + (f" · {peers} peer{'' if peers == 1 else 's'}" if peers else "")
        )
        self._count_chip.setTextFormat(Qt.RichText)
        self._count_chip.setStyleSheet(
            f"background: {bg}; color: {fg}; font-size: 11px; "
            f"padding: 2px 10px; border-radius: 9px;"
        )
        self._count_chip.setToolTip("")

    def _on_refresh_failed(self, msg: str, http_code: int):
        """Categorise the failure so the operator sees something
        actionable instead of a Flask 404 HTML body."""
        if self._fetch_url and self._fetch_url != self._get_server_url():
            QTimer.singleShot(0, self.refresh)
            return
        if self._show_server(self._fetch_url):
            # The rows are still those of the server shown before.
            self._sessions_cache = []
            self._render_sessions([])
            self._exit_unsupported_mode()
        show_no_answer(self._count_chip, http_code)
        self._empty.set_message(
            "It is not known what runs on this server: it does not answer."
            if not http_code else
            "It is not known what runs on this server.")
        if http_code == 404:
            # The /api/l2/* Blueprint isn't registered on this server.
            # Most common cause: the server is running 0.2.3 or older.
            self._enter_unsupported_mode(
                "Server doesn't expose /api/l2/* — upgrade to "
                "netgen-server ≥ 0.2.4 to use L2 emulation."
            )
            return
        if http_code == 401 or http_code == 403:
            self._info_label.setStyleSheet("color: #b45309; font-size: 11px;")
            self._info_label.setText(
                f"Auth failed ({http_code}). Set NETGEN_AUTH_TOKEN "
                "(operator or admin role) and restart the client."
            )
            return
        self._info_label.setStyleSheet("color: #b45309; font-size: 11px;")
        self._info_label.setText(fetch_problem(http_code), msg)

    def _enter_unsupported_mode(self, reason: str):
        """The server doesn't support L2 emulation. Slow the poll
        cadence and tell the operator why.

        We deliberately keep the Start button ENABLED — disabling it
        silently is bad UX because the operator clicks it, nothing
        happens, and they don't connect that to the small text in the
        status label. Instead, Start is intercepted in
        `_on_start_clicked` and shows the same message in a modal
        QMessageBox the moment the operator clicks."""
        self._unsupported_reason = reason
        self._info_label.setStyleSheet("color: #b45309; font-size: 11px;")
        self._info_label.setText(reason)
        self._count_chip.setText("unavailable")
        self._count_chip.setStyleSheet(
            "background: #fef3c7; color: #b45309; font-size: 11px; "
            "padding: 2px 10px; border-radius: 9px;"
        )
        self._count_chip.setToolTip("")
        if getattr(self, "_unsupported", False):
            return
        self._unsupported = True
        # Tooltip on the button for hover-discovery.
        self._start_btn.setToolTip(reason)
        # Slow the timer way down — once a minute is plenty for
        # detecting that the operator upgraded the server.
        try:
            self._timer.setInterval(60_000)
        except Exception:
            pass
        # Make sure the table is empty so a stale row doesn't suggest
        # a session exists when the surface is actually unavailable.
        self._peers_cache = None
        self._sessions_cache = []
        self._render_sessions([])

    def _exit_unsupported_mode(self):
        """The server is responding to /api/l2/sessions again — restore
        normal poll cadence."""
        if not getattr(self, "_unsupported", False):
            return
        self._unsupported = False
        self._unsupported_reason = ""
        self._start_btn.setToolTip("")
        try:
            self._timer.setInterval(self.POLL_INTERVAL_MS)
        except Exception:
            pass

    # ------------------------------------------------------------------
    @staticmethod
    def _fmt_count(n) -> str:
        """Thousands-separated integer; '0' falls through unchanged."""
        try:
            return f"{int(n):,}"
        except (TypeError, ValueError):
            return str(n)

    @staticmethod
    def _fmt_bytes(n) -> str:
        """Human-readable byte size (B/KB/MB/GB/TB)."""
        try:
            b = float(n)
        except (TypeError, ValueError):
            return str(n)
        for unit in ("B", "KB", "MB", "GB"):
            if b < 1024.0:
                return f"{int(b)} {unit}" if unit == "B" else f"{b:.1f} {unit}"
            b /= 1024.0
        return f"{b:.1f} TB"

    @staticmethod
    def _fmt_uptime(s) -> str:
        """Compact uptime, e.g. '47s', '5m 9s' or '50h 57m'."""
        try:
            total = int(float(s))
        except (TypeError, ValueError):
            return "—"
        if total <= 0:
            return "0s"
        h, rem = divmod(total, 3600)
        m, sec = divmod(rem, 60)
        if h:
            return f"{h}h {m}m"
        if m:
            return f"{m}m {sec}s"
        return f"{sec}s"

    def _rows_for(self, sessions) -> List[Dict[str, Any]]:
        """One row per emulation, then one per peer that no emulation of
        its protocol answers on that port."""
        links = (self._peers_cache or {}).get("sessions") or {}
        by_id = {p.get("id"): p for p in self._peers()}
        rows, taken = [], set()
        for s in sessions:
            sid = str(s.get("session_id", ""))
            link = links.get(sid) or {}
            mine = [by_id[i] for i in link.get("peers") or () if i in by_id]
            # First one that is there, with an address of our own kind: a router
            # talks PIM over IPv4 and IPv6.
            v6 = ":" in str((s.get("config") or {}).get("src_ip") or "")
            mine.sort(key=lambda p: (bool(p.get("lost")), (
                ":" in str(p.get("address") or "")) != v6))
            taken.update(p["id"] for p in mine)
            rows.append({"key": f"s:{sid}", "sid": sid, "session": s,
                         "peers": mine, "sees_us": link.get("sees_us"),
                         "note": link.get("note")})
        rows += [{"key": f"p:{i}", "sid": "", "session": None, "peers": [p],
                  "sees_us": None}
                 for i, p in by_id.items() if i not in taken]
        return rows

    def _render_sessions(self, sessions: List[Dict[str, Any]]):
        """Show the emulations and the peers. Cells are changed in place, so
        that the selection, the scroll position and a button under the
        mouse survive the refresh every three seconds."""
        rows = self._rows_for(sessions)
        old, new = [r["key"] for r in self._rows], [r["key"] for r in rows]
        chosen = None
        if old != new:
            chosen = {old[i.row()] for i in
                      self._table.selectionModel().selectedRows()
                      if i.row() < len(old)}
            for row in range(self._table.rowCount()):
                self._table.removeCellWidget(row, self.COL_ACTION)
            self._table.setRowCount(len(rows))
        self._rows = rows
        for n, row in enumerate(rows):
            if row["session"] is not None:
                self._fill_session(n, row)
            else:
                self._fill_peer(n, row)
        if chosen is not None:
            # Rows moved: select the same emulations, not the same places.
            # Without a signal for each of them: 500 took a second.
            self._table.blockSignals(True)
            self._table.clearSelection()
            model = self._table.selectionModel()
            for n, key in enumerate(new):
                if key in chosen:
                    model.select(self._table.model().index(n, 0),
                                 model.Select | model.Rows)
            self._table.blockSignals(False)
        self._show_error_columns()
        self._apply_session_filter()
        self._update_buttons()
        self._fit_columns()

    def _on_section_resized(self, col: int, old: int, new: int) -> None:
        if (not self._fitting and old and new and col in self._TEXT_COLS):
            self._sized.add(col)

    def _fit_columns(self) -> None:
        """Give the spare width to the names that don't fit. Their columns
        were too narrow while "Peer state" was half empty."""
        table = self._table
        stretch = (self.COL_PEER_STATE, self.COL_ERR)
        spare = table.viewport().width()
        for col in range(table.columnCount()):
            if table.isColumnHidden(col):
                continue
            if col in stretch:
                spare -= self._STRETCH_MIN
            elif col in self._widths and col not in self._sized:
                spare -= self._widths[col]
            else:
                spare -= table.columnWidth(col)
        metrics = table.fontMetrics()
        self._fitting = True
        try:
            for col, most in self._TEXT_COLS.items():
                if col in self._sized or table.isColumnHidden(col):
                    continue
                texts = {table.item(n, col).text()
                         for n in range(table.rowCount())
                         if table.item(n, col) is not None}
                need = max([metrics.horizontalAdvance(t) for t in
                            sorted(texts, key=len)[-20:]] or [0]) + 14
                extra = max(0, min(min(need, most) - self._widths[col], spare))
                spare -= extra
                if table.columnWidth(col) != self._widths[col] + extra:
                    table.setColumnWidth(col, self._widths[col] + extra)
            # In a narrow window nothing is left to stretch into: they were
            # cut to "eer stat". The table scrolls then.
            head = table.horizontalHeader()
            shown = [col for col in stretch if not table.isColumnHidden(col)]
            left = table.viewport().width() - sum(
                table.columnWidth(col) for col in range(table.columnCount())
                if col not in shown and not table.isColumnHidden(col))
            narrow = left < sum(map(head.sectionSizeHint, shown))
            for col in shown:
                head.setSectionResizeMode(col, QHeaderView.Interactive if narrow else QHeaderView.Stretch)
                if narrow:
                    table.setColumnWidth(col, head.sectionSizeHint(col))
        finally:
            self._fitting = False

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # The table gets its new size after this.
        QTimer.singleShot(0, self._fit_columns)

    def _set(self, row: int, col: int, text, *, color: str = "",
             align=None, bold: bool = False, mono: bool = False,
             tooltip: str = "") -> None:
        item = self._table.item(row, col)
        if item is None:
            item = QTableWidgetItem()
            self._table.setItem(row, col, item)
        text = str(text)
        if item.text() != text:
            item.setText(text)
        item.setForeground(QColor(color or "#0f172a"))
        item.setTextAlignment((align or Qt.AlignLeft) | Qt.AlignVCenter)
        font = QFont("Menlo") if mono else QFont()
        if mono:
            font.setStyleHint(QFont.Monospace)
            font.setPointSize(11)
        font.setBold(bold)
        item.setFont(font)
        # The text itself, for a column that is too narrow for it. As HTML,
        # because a device can put markup into its name.
        item.setToolTip(tooltip or (
            f"<span>{html.escape(text)}</span>" if text else ""))

    def _button(self, row: int, text: str, tip: str, css: str, on_click):
        """The row's button; kept while it stays the same."""
        btn = self._table.cellWidget(row, self.COL_ACTION)
        want = (self._rows[row]["key"], text)
        if btn is not None and btn.property("what") == list(want):
            return
        btn = QPushButton(text)
        btn.setProperty("what", list(want))
        btn.setCursor(Qt.PointingHandCursor)
        btn.setToolTip(tip)
        btn.setStyleSheet(
            "QPushButton { background-color: #ffffff; " + css +
            " padding: 1px 8px; border-radius: 4px; font-size: 10px; } "
            "QPushButton:hover { background-color: #f1f5f9; }"
        )
        btn.clicked.connect(on_click)
        self._table.setCellWidget(row, self.COL_ACTION, btn)

    def _fill_vlan(self, row: int, config: Dict[str, Any]) -> None:
        # "untagged" / "<id> [· p<pcp>]" / "<outer> » <inner>" (QinQ).
        vlan_id = config.get("vlan_id")
        outer_id = config.get("outer_vlan_id")
        text, tip, color = "untagged", "", "#94a3b8"
        if outer_id and vlan_id:
            text, color = f"{outer_id} » {vlan_id}", ""
            tip = (f"802.1ad QinQ: outer S-VLAN {outer_id}"
                   f" (pcp {config.get('outer_vlan_pcp') or 0})"
                   f", inner C-VLAN {vlan_id}"
                   f" (pcp {config.get('vlan_pcp') or 0})")
        elif vlan_id:
            pcp = config.get("vlan_pcp") or 0
            text, color = f"{vlan_id}" + (f" · p{pcp}" if pcp else ""), ""
        self._set(row, self.COL_VLAN, text, align=Qt.AlignCenter,
                  color=color, tooltip=tip)

    def _fill_session(self, n: int, row: Dict[str, Any]) -> None:
        sess, sid = row["session"], row["sid"]
        counters = sess.get("counters", {}) or {}
        proto = str(sess.get("protocol", "")).lower()
        running = bool(sess.get("running"))
        self._set(n, self.COL_STATUS,
                  "● Running" if running else "● Stopped",
                  color="#16a34a" if running else "#94a3b8",
                  align=Qt.AlignCenter,
                  tooltip=html.escape(f"Session {sid}"))
        self._set(n, self.COL_PROTO, proto.upper(), bold=True,
                  color=self._PROTO_COLORS.get(proto, "#334155"),
                  align=Qt.AlignCenter)
        self._set(n, self.COL_IFACE, sess.get("iface", ""))
        self._fill_vlan(n, sess.get("config", {}) or {})
        self._fill_peer_cells(n, row)
        self._set(n, self.COL_FRAMES,
                  self._fmt_count(counters.get("frames_sent", 0)),
                  align=Qt.AlignRight)
        failed = counters.get("frames_failed", 0) or 0
        self._set(n, self.COL_FAILED, self._fmt_count(failed),
                  align=Qt.AlignRight,
                  color="#dc2626" if failed else "#94a3b8")
        self._set(n, self.COL_BYTES,
                  self._fmt_bytes(counters.get("bytes_sent", 0)),
                  align=Qt.AlignRight)
        self._set(n, self.COL_UPTIME,
                  self._fmt_uptime(counters.get("uptime_s", 0)),
                  align=Qt.AlignRight)
        # Session ID — monospaced, truncated, full value on hover.
        self._set(n, self.COL_SID,
                  (sid[:10] + "…") if len(sid) > 11 else sid,
                  mono=True, color="#64748b", tooltip=sid)
        # v0.2.84: 200 keeps a scapy error readable; all of it on hover.
        err = counters.get("last_error") or ""
        self._set(n, self.COL_ERR, err[:200],
                  color="#dc2626" if err else "", tooltip=err)
        self._set(n, self.COL_ACTION, "")
        if running:
            self._button(n, "Stop", "Stop this emulation.",
                         "color: #b91c1c; border: 1px solid #fca5a5;",
                         lambda _checked=False, _sid=sid:
                         self._stop_session_by_id(_sid))
        else:
            self._table.removeCellWidget(n, self.COL_ACTION)

    def _fill_peer(self, n: int, row: Dict[str, Any]) -> None:
        p = row["peers"][0]
        proto = str(p.get("protocol") or "").lower()
        lost = bool(p.get("lost"))
        self._set(n, self.COL_STATUS, "○ Lost" if lost else "◆ Found",
                  color="#94a3b8" if lost else "#2563eb",
                  align=Qt.AlignCenter,
                  tooltip="A device on this port. No emulation of this "
                          "protocol answers it.")
        self._set(n, self.COL_PROTO, proto.upper(), bold=True,
                  color=self._PROTO_COLORS.get(proto, "#334155"),
                  align=Qt.AlignCenter)
        self._set(n, self.COL_IFACE, p.get("iface") or "")
        self._fill_vlan(n, {"vlan_id": p.get("vlan"),
                            "outer_vlan_id": p.get("outer_vlan")})
        self._fill_peer_cells(n, row)
        for col in (self.COL_FRAMES, self.COL_FAILED, self.COL_BYTES,
                    self.COL_UPTIME, self.COL_SID, self.COL_ERR,
                    self.COL_ACTION):
            self._set(n, col, "")
        if proto in _L2ConfigDialog.PER_PORT:
            self._button(n, "Emulate…",
                         f"Start {proto.upper()} on this port.",
                         "color: #166534; border: 1px solid #86efac;",
                         lambda _checked=False, _i=p.get("iface"), _p=proto:
                         self._on_start_clicked([_i], _p))
        else:
            self._table.removeCellWidget(n, self.COL_ACTION)

    def _neighbor(self, iface: str) -> Optional[Dict[str, Any]]:
        """The device on the port's cable, as LLDP names it."""
        for p in self._peers():
            if (p.get("iface") == iface and not p.get("lost")
                    and p.get("protocol") in ("lldp", "cdp")):
                return p
        return None

    def _fill_peer_cells(self, n: int, row: Dict[str, Any]) -> None:
        peers, session = row["peers"], row["session"]
        device = port = state = tip = ""
        color = near_color = ""
        frames = None
        if peers:
            p = peers[0]
            more = len(peers) - 1
            device = str(p.get("name") or "") + (f"  +{more}" if more else "")
            port = str(p.get("port") or "")
            state = str(p.get("text") or "")
            if p.get("lost") and p.get("age_s") is not None:
                state += f" {self._fmt_uptime(p['age_s'])} ago"
            if p.get("own_port"):
                state += f" · this server's {p['own_port']}"
            if p.get("lost"):
                color = "#94a3b8" if session is None else "#dc2626"
                if session is not None and p.get("protocol") == "vrrp":
                    # Only the master of a group talks, and that is us now.
                    state = (f"Silent for {self._fmt_uptime(p.get('age_s'))}, "
                             "this session is master")
                    color = "#166534"
            elif row["sees_us"] is True:
                state += " · sees us"
                color = "#166534"
            elif row["sees_us"] is False:
                state += " · doesn't see us yet"
                color = "#b45309"
            if row.get("note") and not p.get("lost"):
                state += f" · {row['note']}"
                color = "#b45309"
            heard = [q.get("frames") for q in peers
                     if q.get("frames") is not None]
            frames = sum(heard) if heard else None
            tip = "<hr>".join(self._peer_html(q) for q in peers[:8])
            if any(f.get("busy") and f.get("iface") == p.get("iface")
                   for f in (self._peers_cache or {}).get("ports") or ()):
                tip += ("<hr>More frames come in on this port than can be "
                        "read, so a device may be missing or look lost.")
        elif session is not None and session.get("running") and (
                self._peers_cache or {}).get("supported"):
            iface = session.get("iface") or ""
            proto = str(session.get("protocol") or "").upper()
            state, color = f"No {proto} device heard yet", "#94a3b8"
            gone = ""
            if row["sid"] in self._last_peer:
                name, at = self._last_peer[row["sid"]]
                ago = self._fmt_uptime(time.monotonic() - at)
                state, color = f"Gone, heard {ago} ago", "#b45309"
                gone = tip = (f"{html.escape(str(name))} sent "
                              f"{html.escape(proto)} until {ago} ago.")
                if proto == "VRRP":     # as above, two minutes later
                    state = f"Silent for {ago}, this session is master"
                    color = "#166534"
                    gone = tip = gone + " A backup router is silent."
            for f in self._peers_cache.get("ports") or ():
                if f.get("iface") == iface and (f.get("error")
                                                or f.get("busy")):
                    state = f.get("error") or (
                        f"{state}; more frames come in than can be read")
                    color = "#b45309"
            near = self._neighbor(iface)
            if near:
                device, port = near.get("name") or "", near.get("port") or ""
                near_color = "#94a3b8"
                tip = ((f"{gone}<hr>The device on the cable, from LLDP.<br>"
                        if gone else
                        "The device on the cable, from LLDP. It has not sent "
                        f"{html.escape(proto)} here.<br>")
                       + self._peer_html(near))
        self._set(n, self.COL_PEER, device, color=near_color, tooltip=tip)
        self._set(n, self.COL_PEER_PORT, port, color=near_color, tooltip=tip)
        self._set(n, self.COL_PEER_STATE, state, color=color, tooltip=tip)
        self._set(n, self.COL_FRAMES_RX,
                  "" if frames is None else self._fmt_count(frames),
                  align=Qt.AlignRight)

    def _peer_facts(self, p: Dict[str, Any]) -> List[tuple]:
        """[(label, value)] of what is known about a peer."""
        info = p.get("info") or {}
        out = [("Device", p.get("name")), ("Port", p.get("port")),
               ("State", p.get("text")), ("Address", p.get("address")),
               ("MAC", p.get("mac"))]
        proto = p.get("protocol")
        if proto in ("lldp", "cdp"):
            out += [("Management", ", ".join(info.get("mgmt_ips") or [])),
                    ("Kind", ", ".join(info.get("capabilities") or [])),
                    ("Chassis ID", info.get("chassis_id")),
                    ("Port ID", info.get("port_id")),
                    ("Port text", info.get("port_descr")),
                    ("System", info.get("sys_descr"))]
        elif proto == "lacp":
            for who in ("actor", "partner"):
                x = info.get(who) or {}
                flags = [name for bit, name, _tip in _LacpState.FLAGS
                         if int(x.get("state") or 0) & bit]
                out.append((
                    "It says" if who == "actor" else "It hears",
                    f"system {x.get('system')}, key {x.get('key')}, "
                    f"port {x.get('port')}: {', '.join(flags) or 'no flag'}"))
        else:
            out += [(k.replace("_", " ").capitalize(),
                     ", ".join(map(str, v)) if isinstance(v, list) else v)
                    for k, v in info.items()]
        if p.get("own_port"):
            out.append(("Note", f"This is port {p['own_port']} of the "
                                "same server."))
        if p.get("source") == "lldpd":
            out.append(("Known from", "the server's LLDP service"))
        elif p.get("age_s") is not None:
            out.append(("Heard", f"{self._fmt_count(p.get('frames'))} frames, "
                                 f"the last {self._fmt_uptime(p['age_s'])} ago"))
        return [(k, str(v)) for k, v in out if v not in (None, "", [])]

    def _peer_html(self, p: Dict[str, Any]) -> str:
        # Devices write these texts themselves: never as markup.
        return "<br>".join(f"<b>{html.escape(k)}:</b> {html.escape(v)}"
                           for k, v in self._peer_facts(p))

    # ------------------------------------------------------------------
    def _chosen_rows(self) -> List[Dict[str, Any]]:
        return [self._rows[i.row()] for i in
                self._table.selectionModel().selectedRows()
                if i.row() < len(self._rows)
                and not self._table.isRowHidden(i.row())]

    def _update_buttons(self) -> None:
        self._stop_btn.setEnabled(any(r["sid"] for r in self._chosen_rows()))
        self._stop_all_btn.setEnabled(bool(self._sessions_cache)
                                      or any(r["sid"] for r in self._rows))

    def _on_header_menu(self, pos) -> None:
        menu = QMenu(self)
        for col, name in enumerate(self.COLUMNS[:-1]):
            act = menu.addAction(name)
            act.setCheckable(True)
            act.setChecked(not self._table.isColumnHidden(col))
            act.setEnabled(col != self.COL_STATUS)
            act.toggled.connect(lambda on, c=col: self._set_column(c, on))
        menu.exec_(self._table.horizontalHeader().mapToGlobal(pos))

    def _set_column(self, col: int, on: bool) -> None:
        self._columns_set[col] = on
        self._table.setColumnHidden(col, not on)

    def _show_error_columns(self) -> None:
        """The error columns take no room while there is no error, and those
        of an emulation none while only peers are shown."""
        counters = [(r["session"] or {}).get("counters") or {}
                    for r in self._rows]
        for col, field in ((self.COL_ERR, "last_error"),
                           (self.COL_FAILED, "frames_failed")):
            on = self._columns_set.get(col, any(c.get(field) for c in counters))
            self._table.setColumnHidden(col, not on)
        emulated = not self._rows or any(r["session"] for r in self._rows)
        for col in (self.COL_FRAMES, self.COL_UPTIME):
            self._table.setColumnHidden(
                col, not self._columns_set.get(col, emulated))

    def _on_row_menu(self, pos) -> None:
        index = self._table.indexAt(pos)
        if not index.isValid() or index.row() >= len(self._rows):
            return
        row = self._rows[index.row()]
        session = row["session"]
        iface = (session or row["peers"][0]).get("iface") or ""
        # While the menu is open the rows may become those of another server.
        url = self._rows_url()
        menu = QMenu(self)
        menu.addAction("Details…", lambda k=row["key"]: self._show_details_of(k))
        menu.addAction(f"Start emulation on {iface}…",
                       lambda: self._on_start_clicked([iface], url=url))
        if session is not None:
            menu.addSeparator()
            if session.get("running"):
                menu.addAction("Stop", lambda s=row["sid"]:
                               self._stop_session_by_id(s, url))
            menu.addAction("Copy session ID", lambda s=row["sid"]:
                           QApplication.clipboard().setText(s))
        menu.addSeparator()
        menu.addAction("Copy", self._copy_rows)
        menu.addAction("Copy all rows", lambda: self._copy_rows(every=True))
        menu.exec_(self._table.viewport().mapToGlobal(pos))

    def _copy_rows(self, every: bool = False) -> None:
        """Copy the selected rows, or all that the filter shows, as a table
        for a mail or a spreadsheet."""
        table = self._table
        cols = [c for c in range(self.COL_ACTION)
                if not table.isColumnHidden(c)]
        model = table.selectionModel()
        lines = ["\t".join(self.COLUMNS[c] for c in cols)]
        for n in range(table.rowCount()):
            if table.isRowHidden(n) or not (
                    every or model.isRowSelected(n, table.rootIndex())):
                continue
            items = [table.item(n, c) for c in cols]
            lines.append("\t".join(
                " ".join(i.text().split()) if i else "" for i in items))
        if len(lines) > 1:
            QApplication.clipboard().setText("\n".join(lines))

    def eventFilter(self, obj, event):
        # Else the window's own Copy takes the key, and that one is for
        # streams.
        if (event.type() in (QEvent.ShortcutOverride, QEvent.KeyPress)
                and event.matches(QKeySequence.Copy)):
            if event.type() == QEvent.KeyPress:
                self._copy_rows()
            event.accept()
            return True
        return super().eventFilter(obj, event)

    def _show_details(self, row: int) -> None:
        if 0 <= row < len(self._rows):
            self._show_details_of(self._rows[row]["key"])

    def _details_html(self, row: Dict[str, Any]) -> str:
        def table(title, facts):
            return (f"<h3>{html.escape(title)}</h3><table cellpadding='3'>"
                    + "".join(
                        f"<tr><td style='color:#64748b'>{html.escape(str(k))}"
                        f"</td><td>{html.escape(str(v))}</td></tr>"
                        for k, v in facts) + "</table>")
        out = []
        s = row["session"]
        if s is not None:
            c = s.get("counters") or {}
            out.append(table(
                f"{str(s.get('protocol', '')).upper()} on {s.get('iface', '')}",
                [("Session", row["sid"]),
                 ("Status", "running" if s.get("running") else "stopped"),
                 ("Frames sent", self._fmt_count(c.get("frames_sent", 0))),
                 ("Frames failed", self._fmt_count(c.get("frames_failed", 0))),
                 ("Bytes sent", self._fmt_bytes(c.get("bytes_sent", 0))),
                 ("Uptime", self._fmt_uptime(c.get("uptime_s", 0))),
                 ("Last error", c.get("last_error") or "none")]))
            out.append(table("Settings", [
                (k.replace("_", " "),
                 ", ".join(map(str, v)) if isinstance(v, list) else v)
                for k, v in (s.get("config") or {}).items()
                if v not in (None, "")]))
        for p in row["peers"]:
            out.append(table(
                f"Peer ({str(p.get('protocol') or '').upper()})",
                self._peer_facts(p)))
        if s is not None and not row["peers"]:
            out.append("<p style='color:#64748b'>No peer heard yet.</p>")
        return "".join(out)

    def _show_details_of(self, key: str) -> None:
        row = next((r for r in self._rows if r["key"] == key), None)
        if row is None:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("L2 emulation details" if row["session"]
                           else "Peer details")
        dlg.resize(620, 520)
        col = QVBoxLayout(dlg)
        view = QTextBrowser()
        view.setOpenLinks(False)
        view.setHtml(self._details_html(row))
        col.addWidget(view, 1)
        close = QDialogButtonBox(QDialogButtonBox.Close)
        close.rejected.connect(dlg.reject)
        col.addWidget(close)
        dlg.exec_()

    def _apply_session_filter(self, *_args) -> None:
        """Substring filter on what the row shows, the peer's addresses and
        the session_id. Hides non-matching rows; empty filter shows all.
        Called on every textChanged and re-applied on every render so the
        filter survives the 3 s poll. v0.2.84."""
        needle = ""
        try:
            needle = self._filter_edit.text().strip().lower()
        except Exception:
            return
        for row in range(self._table.rowCount()):
            if not needle:
                self._table.setRowHidden(row, False)
                continue
            hay = []
            if row < len(self._rows):
                hay = [self._rows[row]["sid"].lower()]
                for p in self._rows[row]["peers"]:
                    hay += [str(p.get("address") or "").lower(),
                            str(p.get("mac") or "").lower()]
            for col in (self.COL_PROTO, self.COL_IFACE, self.COL_VLAN,
                        self.COL_PEER, self.COL_PEER_PORT,
                        self.COL_PEER_STATE, self.COL_STATUS):
                item = self._table.item(row, col)
                if item is not None:
                    hay.append(item.text().lower())
            self._table.setRowHidden(row, not any(needle in h for h in hay))
        self._empty.refresh()
        self._update_buttons()

    def _stop_session_by_id(self, session_id: str,
                            url: Optional[str] = None) -> None:
        """Stop one specific session — invoked by the per-row Stop
        button (v0.2.84). v0.5.252 (audit L2-6): now uses the shared
        `_start_l2_stop_worker` so the click doesn't block the UI
        thread on a slow / unreachable server."""
        if not session_id:
            return
        url = url or self._rows_url()
        if not url:
            return
        self._start_l2_stop_worker(url.rstrip("/"), [session_id], all_flag=False)

    # ------------------------------------------------------------------
    def _on_start_clicked(self, ports: Optional[List[str]] = None,
                          protocol: str = "", url: Optional[str] = None):
        # If the refresh path has already flagged this server as not
        # supporting L2, short-circuit BEFORE opening the dialog. No
        # point filling out 8 fields just to fail at POST time.
        # The rows' own buttons mean the server of the rows.
        url = url or (self._rows_url() if ports else self._get_server_url())
        if (getattr(self, "_unsupported", False)
                and url in (self._shown_url, "", None)):
            QMessageBox.information(
                self, "L2 emulation unavailable",
                self._unsupported_reason or
                "The server doesn't expose /api/l2/* — upgrade to "
                "netgen-server ≥ 0.2.4 to use L2 emulation."
            )
            return

        if not url:
            QMessageBox.warning(self, "No server",
                                no_server_text(self._parent_window))
            return

        chosen = ports or self._selected_ports(url)
        known = self._known_ports(url, chosen)
        dlg = _L2ConfigDialog(
            self, default_iface=self._guess_default_iface(), ports=known,
            selected=chosen, protocol=protocol, server=self._server_name(url),
            management_known=(self._management_known
                              and self._shown_url == url))
        self._ask_and_start(dlg, url)

    def _ask_and_start(self, dlg: "_L2ConfigDialog", url: str) -> None:
        """Show the dialog and send what it says. After a refusal the same
        dialog comes back, with everything that was typed."""
        if dlg.exec_() != QDialog.Accepted:
            return
        payload = dlg.accepted_payload()
        if not payload:
            return
        proto = payload["protocol"]
        body = payload["body"]

        # v0.3.8: dispatch the start POST on a worker thread so the
        # GUI doesn't freeze for up to 15 s while the server processes
        # the request. Pre-v0.3.8 a slow / unreachable server parked
        # the entire client window — clicking Start with the
        # server hung gave you nothing to do except wait or kill
        # the client. Branching logic for 200 / 404 / 401-403 / other
        # is preserved, just dispatched off the success/failure
        # signals instead of run inline.
        worker = _JsonPostWorker(
            f"{url}/api/l2/{proto}/start",
            json_body=body,
            # BFD asks for the address of each peer first, on each port one
            # after the other, and waits seconds for one that is silent.
            timeout_s=(60.0 if "ifaces" in body or body.get("count") else 15.0)
            + (3.0 * int(body.get("count") or 1) if proto == "bfd" else 0.0),
        )
        # Reuse the same keepalive pin as the refresh worker so the
        # GC can't free the QThread mid-run (the v0.2.20-v0.2.25
        # SIGABRT class).
        try:
            from utils.qthread_keepalive import keep
            keep(worker)
        except Exception:
            pass
        # v0.5.271 (L2-E1): the scale response carries session_ids +
        # count. When count > 1 (or diverges from the requested
        # scale, i.e. partial-success), pop a short info dialog so
        # the operator knows how many sessions actually landed and
        # can spot fan-out failures immediately. Successful count=1
        # keeps the pre-fix quiet path.
        worker.finished_ok.connect(
            lambda payload, _code: self._on_start_ok(payload)
        )
        several = "ifaces" in body

        def _failed(msg, code):
            if several and code == 400 and "missing field: iface" in msg:
                if ask_again(self, "This server can start on one port at a "
                             "time only. Upgrade it, or start the ports one "
                             "by one."):
                    self._ask_and_start(dlg, url)
                return
            self._on_start_failed(msg, code, dlg, url)
        worker.failed.connect(_failed)
        worker.start()

    def _on_start_ok(self, payload: Dict[str, Any]) -> None:
        """v0.5.271 (L2-E1): success dispatcher. For scaled starts
        (`count > 1` in the response) pop an info box summarising
        how many sessions came up; on partial success (fewer sids
        than requested) escalate to warning styling so the operator
        sees it. Always fires the 150ms refresh so the sessions
        table populates."""
        try:
            spawned = int(payload.get("count") or 0)
            requested = int(payload.get("requested") or 0)
            sids = payload.get("session_ids") or []
        except (TypeError, ValueError):
            spawned = requested = 0
            sids = []
        results = payload.get("results") or []
        if results:
            self._report_ports(payload, results, spawned, requested)
        elif spawned > 1 or requested > 1:
            if spawned < requested:
                QMessageBox.warning(
                    self, "Scale start partial",
                    f"Requested {requested} sessions but the server "
                    f"only spawned {spawned}. Check the L2 sessions "
                    f"table's Last Error column and the server log "
                    f"for the failed instances."
                )
            else:
                QMessageBox.information(
                    self, "Scale start OK",
                    f"Spawned {spawned} sessions on the interface — "
                    f"they appear in the L2 sessions table below."
                )
        QTimer.singleShot(150, self.refresh)

    def _report_ports(self, payload, results, spawned, requested) -> None:
        """What a start on several ports gave."""
        proto = str(payload.get("protocol") or "").upper()
        bad = [r for r in results if r.get("error")]
        if not bad and spawned >= requested:
            self._notice(f"{proto} started on {len(results)} ports.")
            return
        text = (f"{proto} started on {len(results) - len(bad)} of "
                f"{len(results)} ports.")
        if bad:
            text += "\n\n" + "\n".join(
                f"{r.get('iface')}: {r['error']}" for r in bad[:12])
            if len(bad) > 12:
                text += f"\n… and {len(bad) - 12} more"
        else:
            text += (f"\n\nOnly {spawned} of {requested} sessions run; the "
                     "server's log says why.")
        QMessageBox.warning(self, "Not all ports started", text)

    def _on_start_failed(self, msg: str, http_code: int,
                         dlg: "_L2ConfigDialog", url: str) -> None:
        """v0.3.8: dispatcher for the async start POST's failed
        signal. Preserves the pre-v0.3.8 branching (404 → server
        too old, 401/403 → auth, else → generic) but now runs from
        the worker callback instead of inline so the GUI stayed
        responsive while the POST was in flight."""
        if http_code == 404:
            full = (
                "The server doesn't expose /api/l2/* — upgrade to "
                "netgen-server ≥ 0.2.4 to use L2 emulation."
            )
            if url == self._rows_url():
                self._enter_unsupported_mode(full)
            QMessageBox.information(self, "L2 emulation unavailable", full)
            return
        if http_code in (401, 403):
            QMessageBox.warning(
                self, "Authentication failed",
                f"Server returned {http_code}. Set "
                f"NETGEN_AUTH_TOKEN with operator-or-admin role and "
                f"restart the client."
            )
            return
        if ask_again(self, start_problem(msg, http_code)):
            self._ask_and_start(dlg, url)

    @staticmethod
    def _skip_as_default_iface(name: str) -> bool:
        """True for interfaces that must never be the L2 default.

        L2 emulation frames (LACP/LLDP/VRRP/IGMP/PIM/BFD) have to egress a
        real NIC toward the switch — loopback delivers them nowhere. The
        server's /api/interfaces list frequently returns 'lo' FIRST, so
        the old `ifaces[0]` pick defaulted the dialog to loopback. Skip
        loopback and obvious virtual/non-egress devices.
        """
        n = (name or "").strip().lower()
        if not n:
            return True
        if n in ("lo", "lo0", "loopback"):
            return True
        return n.startswith(("vrf-", "docker", "br-", "veth", "virbr", "tap", "tun"))

    def _server_entry(self, url: str) -> Dict[str, Any]:
        return server_entry(self._parent_window, url)

    def _server_name(self, url: str) -> str:
        return server_name(self._parent_window, url)

    def _selected_ports(self, url: str) -> List[str]:
        """The ports chosen in the tree, of this server only."""
        out = []
        try:
            for item in self._parent_window.server_tree.selectedItems():
                tg = item.parent()
                if tg is not None and tg.text(1).rstrip("/") == url.rstrip("/"):
                    out.append(item.text(0).strip())
        except (AttributeError, RuntimeError):
            pass
        return [p for p in out if p and p not in ("lo", "lo0")]

    def _known_ports(self, url: str, chosen: List[str]) -> List[Dict[str, Any]]:
        """The ports to offer: those of the tree, with what the server says
        about them, its network cards first."""
        entry = self._server_entry(url)
        removed = getattr(self._parent_window, "removed_interfaces", None) or ()
        cache = self._peers_cache if self._shown_url == url else None
        facts = self._port_facts if self._shown_url == url else {}
        out: Dict[str, Dict[str, Any]] = {}

        def add(name, p):
            if not name or name in out or name in ("lo", "lo0"):
                return
            if (f"TG {entry.get('tg_id')} - {name}" in removed
                    or (name not in facts and name not in chosen and (
                        self._skip_as_default_iface(name)
                        or name.lower().startswith(self._CONTAINER_PORTS)))):
                return
            near = self._neighbor(name) if cache else None
            out[name] = {
                "iface": name, "up": p.get("up"),
                "speed_mbps": p.get("speed_mbps"), "mac": p.get("mac"),
                "management": bool(p.get("management")),
                "management_why": p.get("management_why") or "",
                # Not a network card: a bond or VLAN port.
                "virtual": bool(facts) and not (
                    facts.get(name) or {}).get("card"),
                "neighbor": " ".join(filter(None, (
                    near.get("name"), near.get("port")))) if near else "",
            }
        # The tree reads its list once; the statistics ask every few seconds.
        live = getattr(self._parent_window, "_live_ports", None) or {}
        for ent in (live.get(entry.get("address"))
                    or entry.get("interfaces") or ()):
            # Linux, and so this tab, can not use a card that DPDK has.
            if isinstance(ent, dict) and ent.get("status") != "DPDK":
                name = ent.get("name") or ""
                now = {"up": ent.get("status") != "down",
                       "speed_mbps": ent.get("speed"),
                       "mac": ent.get("mac_address")}
                fact = facts.get(name) or {}
                # With "Find peers" off the facts are old: only what that
                # list does not have is taken from them.
                add(name, fact if fact and cache else {**fact, **now})
        if cache or not out:
            for name, f in facts.items():
                add(name, f)
        return sorted(out.values(), key=lambda p: (
            p["virtual"], p["management"], not p["up"]))

    def _guess_default_iface(self) -> str:
        """Pick a sane default EGRESS interface for the dialog.

        v0.5.268 (L2-B1): prefer the interface the operator has
        currently selected in the TG ID/Interface tree on the
        Streams tab. Pre-fix `_guess_default_iface` always picked
        the first non-loopback iface from the server's cached
        list, silently overriding whatever the operator had
        clicked in the tree. If they didn't notice, LLDP (or
        LACP / VRRP / BFD / …) egressed the wrong port.

        Fallback chain:
        1. Currently-selected leaf item in `server_tree` whose
           text is an interface name (not a "TG N" group row).
        2. First non-loopback, non-virtual interface from the
           first online server's cached list.
        3. "eth0" as a last-resort literal.
        """
        # 1. TG-tab selection.
        try:
            mw = self._parent_window
            tree = getattr(mw, "server_tree", None)
            if tree is not None:
                for item in (tree.selectedItems() or []):
                    for col in (0, 1):
                        _txt = (item.text(col) or "").strip()
                        # Skip group rows like "TG 0", empty rows, and
                        # server-address rows like "http://...:5050".
                        if (_txt
                                and not _txt.startswith(("TG ", "tg "))
                                and "://" not in _txt
                                and not self._skip_as_default_iface(_txt)):
                            return _txt
        except Exception:
            pass
        # 2. First cached interface.
        try:
            mw = self._parent_window
            servers = getattr(mw, "server_interfaces", []) or []
            for s in servers:
                for ent in (s.get("interfaces") or []):
                    name = ent.get("name") if isinstance(ent, dict) else ent
                    if name and not self._skip_as_default_iface(name):
                        return name
        except Exception:
            pass
        return "eth0"

    # ------------------------------------------------------------------
    def _on_stop_selected(self):
        url = self._rows_url()
        if not url:
            return
        sids = [r["sid"] for r in self._chosen_rows() if r["sid"]]
        if not sids:
            QMessageBox.information(
                self, "Stop selected",
                "Select one or more session rows first."
            )
            return
        # v0.5.252 (audit L2-6): fire the stop POSTs from a
        # background QThread so the UI stays responsive. Pre-fix
        # this looped requests.post(timeout=5) on the Qt main
        # thread — 8 selected rows against an unreachable server
        # froze the client for 40s (beach-ball on macOS).
        self._start_l2_stop_worker(url, sids, all_flag=False)

    def _on_stop_all(self):
        url = self._rows_url()
        if not url:
            return
        confirm = QMessageBox.question(
            self, "Stop all L2 sessions",
            "Stop every running L2 emulation session on "
            f"{self._server_name(url)}?\n"
            "This affects every operator currently using the L2 emulator.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return
        # v0.5.252 (audit L2-6): background worker, same rationale as
        # _on_stop_selected.
        self._start_l2_stop_worker(url, sids=None, all_flag=True)

    # ------------------------------------------------------------------
    def _start_l2_stop_worker(self, url, sids, all_flag):
        """v0.5.252 (audit L2-6): background QThread that fires the
        stop POSTs so the Qt main thread never blocks on
        requests.post. Refreshes the session table when the worker
        finishes. Handles both `stop selected` (list of session_ids)
        and `stop all` (single body-less request).
        """
        from PyQt5.QtCore import QThread, pyqtSignal
        from utils.server_errors import request_error_reason, response_reason
        names = {r["sid"]: f"{str(r['session'].get('protocol') or '').upper()} on "
                           f"{r['session'].get('iface') or 'its port'}"
                 for r in self._rows if r["sid"] and r["session"]}

        class _L2StopWorker(QThread):
            done = pyqtSignal(int, list)  # (ok_count, errors_list)

            def __init__(self, url, sids, all_flag, headers):
                super().__init__()
                self._url = url
                self._sids = sids or []
                self._all = bool(all_flag)
                self._headers = headers or {}

            def run(self):
                _errs = []
                _ok = 0
                if self._all:
                    try:
                        r = requests.post(
                            f"{self._url}/api/l2/stop", json={},
                            headers=self._headers, timeout=10,
                        )
                        if r.status_code == 200:
                            _ok = int((r.json() or {}).get("count", 1))
                        else:
                            _errs.append(response_reason(r))
                    except Exception as exc:
                        _errs.append(request_error_reason(exc))
                else:
                    for sid in self._sids:
                        try:
                            r = requests.post(
                                f"{self._url}/api/l2/stop",
                                json={"session_id": sid},
                                headers=self._headers, timeout=5,
                            )
                            # "stopped" is false when it had ended before,
                            # as with a second click on Stop.
                            if r.status_code == 200:
                                _ok += 1
                            else:
                                _errs.append(f"{names.get(sid, sid)}: {response_reason(r)}")
                        except Exception as exc:
                            _errs.append(f"{names.get(sid, sid)}: {request_error_reason(exc)}")
                self.done.emit(_ok, _errs)

        _w = _L2StopWorker(url, sids, all_flag, self._auth_headers())
        # Keepalive so PyQt5 5.15.11 + Python 3.14 doesn't SIGABRT on
        # "QThread: Destroyed while thread is still running" — same
        # pattern the fetch worker + BGP / OSPF / ISIS refreshers use.
        if not hasattr(self, "_l2_stop_workers"):
            self._l2_stop_workers = []
        self._l2_stop_workers.append(_w)

        def _on_done(ok_count, errors, w=_w):
            try:
                self._l2_stop_workers.remove(w)
            except (ValueError, AttributeError):
                pass
            if errors:
                _msg = "\n".join([f"{len(errors)} could not be stopped"
                                  + (f", {ok_count} stopped:" if ok_count else ":"), *errors[:6]])
                if len(errors) > 6:
                    _msg += f"\n… and {len(errors) - 6} more"
                QMessageBox.warning(self, "Stop L2 sessions", _msg)
            QTimer.singleShot(150, self.refresh)

        _w.done.connect(_on_done)
        _w.start()

    # ------------------------------------------------------------------
    def cleanup_threads(self):
        """Stop the poll timer + drop the fetch worker on app close."""
        try:
            self._timer.stop()
        except Exception:
            pass
        try:
            if self._fetch_worker is not None:
                if self._fetch_worker.isRunning():
                    self._fetch_worker.wait(1000)
        except RuntimeError:
            pass
