"""Topology tab — IXIA IXNetwork-style fabric view.

Modelled after IXNetwork's topology canvas:

  * **Port lane** at the bottom — one badge per unique server-side
    interface (e.g. eth0, ens1). Devices visually sit on top of the
    port they bind to, like emulated DUTs on a test port.
  * **Device cards** stacked above their port: header with device
    name + instance count, a vertical stack of protocol chips
    (ETH → IPv4 → IPv6 → BGP → OSPF → IS-IS → DHCP) colour-coded
    by status, and a status LED indicating the rolled-up health.
  * **Cables** from each device card down to its port (thick green).
  * **Protocol edges** between device cards for BGP / OSPF / IS-IS
    peerings, dashed for the IGPs, solid grey for BGP, offset
    perpendicular when multiple protocols share a pair.
  * **Right-side property panel** that updates on selection — shows
    device metadata, per-protocol state, recent state-history rows.
  * **Layout toggle** — Hierarchical (ports-at-bottom, default) vs.
    Circular (legacy MVP layout). Persisted via QSettings.

All read-only; no drag-from-palette creation workflow. To add or
change devices, use the Devices tab — this view shows changes when it is
opened, on Refresh, and live while it is open.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

import requests

from PyQt5.QtCore import (
    Qt, QRectF, QPointF, QSettings, QThread, QTimer, pyqtSignal,
)
from PyQt5.QtGui import (
    QBrush, QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen,
)
from PyQt5.QtWidgets import (
    QGraphicsItem, QGraphicsScene, QGraphicsView,
    QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
    QGraphicsRectItem, QGraphicsTextItem, QGraphicsPathItem,
    QGraphicsEllipseItem,
    QSplitter, QFrame, QComboBox, QSizePolicy, QMessageBox,
    QTextEdit, QScrollArea,
)

from widgets.l2_emulation_tab import (
    StatusLine, chosen_server, fetch_problem, no_server_text, server_name,
)


logger = logging.getLogger(__name__)


# ====================================================================
# Visual constants — keep the IXIA-ish palette in one place so it's
# easy to retheme later.
# ====================================================================

COLOR_BG               = "#f5f5f7"
COLOR_CARD_BORDER      = "#1f2937"
COLOR_CARD_FILL        = "#ffffff"
COLOR_PORT_FILL        = "#14532d"   # IXIA-green port badge
COLOR_PORT_TEXT        = "#f0fdf4"
COLOR_CABLE            = "#16a34a"
COLOR_LED_UP           = "#16a34a"
COLOR_LED_PARTIAL      = "#d97706"
COLOR_LED_DOWN         = "#dc2626"
COLOR_LED_IDLE         = "#94a3b8"

# Protocol chip colours — each chip is keyed to its "configured-and-
# up" state. The fill comes from a (configured, up) tuple lookup.
CHIP_PALETTE: Dict[str, Tuple[str, str, str]] = {
    # protocol_key: (border, fill_idle, fill_up)
    "ETH":  ("#475569", "#e2e8f0", "#cbd5e1"),
    "IPv4": ("#1d4ed8", "#dbeafe", "#bfdbfe"),
    "IPv6": ("#4338ca", "#e0e7ff", "#c7d2fe"),
    "BGP":  ("#a16207", "#fef3c7", "#bbf7d0"),
    "OSPF": ("#7c3aed", "#ede9fe", "#bbf7d0"),
    "ISIS": ("#0891b2", "#cffafe", "#bbf7d0"),
    "DHCP": ("#be185d", "#fce7f3", "#bbf7d0"),
}

# Up-state strings every protocol uses (broad enough to catch FRR,
# legacy OSTG, and ARP variants).
UP_STATES = {
    "established", "full", "up", "resolved", "leased", "running",
    # v0.5.229 (audit U monitor-4): DHCP server-mode healthy state is
    # "Server Running" (see utils/dhcp.py:2133 and
    # utils/dhcp_monitor.py) — case-lowered here to match `_is_state_up`
    # which lowercases both operands. Pre-fix, a healthy DHCP server
    # chip rendered red on the Topology canvas because "server running"
    # wasn't recognised as up.
    "server running",
}


# ====================================================================
# Background fetch worker
# ====================================================================


# ====================================================================
# QGraphicsView subclass — handles wheel zoom + Ctrl-+/Ctrl-- shortcuts.
#
# We *must* subclass to override wheelEvent — assigning a Python function
# to `self._view.wheelEvent = ...` on the instance does NOT intercept the
# C++ virtual dispatch in Qt, so the original wheel-handler (vertical
# scroll) was still firing. Subclass + real override fixes it.
# ====================================================================


class _TopologyView(QGraphicsView):
    """QGraphicsView with cursor-anchored wheel zoom + min/max bounds."""

    MIN_SCALE = 0.2
    MAX_SCALE = 6.0

    def __init__(self, scene, parent=None):
        super().__init__(scene, parent)
        self._current_scale = 1.0
        # AnchorUnderMouse keeps the point under the cursor stationary
        # as we scale — feels like IXNetwork / Google Maps.
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.AnchorUnderMouse)
        # Over the canvas, so that it does not move with the scene.
        self._message = QLabel(self)
        self._message.setAlignment(Qt.AlignCenter)
        self._message.setWordWrap(True)
        self._message.setStyleSheet(
            "color: #6b7280; font-size: 13px; background: transparent;")
        self._message.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._message.hide()

    def set_message(self, text: str) -> None:
        """Say why the canvas is empty; "" says nothing."""
        self._message.setText(text)
        self._message.setVisible(bool(text))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._message.setGeometry(self.viewport().geometry())

    def wheelEvent(self, event):
        # Compute new total scale; clamp so users can't zoom into
        # subatomic territory or out to where everything's a dot.
        angle = event.angleDelta().y()
        if angle == 0:
            return
        step = 1.15 if angle > 0 else 1 / 1.15
        new_scale = self._current_scale * step
        # Only in its own direction: "Fit" can go below the limit, and the
        # wheel has to get back from there.
        if (new_scale < self.MIN_SCALE if angle < 0
                else new_scale > self.MAX_SCALE):
            event.accept()
            return
        self._current_scale = new_scale
        self.scale(step, step)
        event.accept()   # swallow so the default vertical-scroll behaviour doesn't also fire

    def zoom_in(self):
        """Programmatic zoom-in (for toolbar buttons / shortcuts)."""
        if self._current_scale * 1.15 > self.MAX_SCALE:
            return
        self._current_scale *= 1.15
        self.scale(1.15, 1.15)

    def zoom_out(self):
        if self._current_scale / 1.15 < self.MIN_SCALE:
            return
        self._current_scale /= 1.15
        self.scale(1 / 1.15, 1 / 1.15)

    def zoom_reset(self):
        """Restore scale to 1.0 — useful when the user has zoomed
        themselves into a corner and just wants to start over."""
        if self._current_scale == 1.0:
            return
        inverse = 1.0 / self._current_scale
        self.scale(inverse, inverse)
        self._current_scale = 1.0


class _JsonFetchWorker(QThread):
    """Background HTTP-GET worker so the GUI stays responsive while
    /api/device/database/devices resolves. See git history for the
    rationale on the dangling-handle pattern fixed in _on_worker_finished."""

    finished_ok = pyqtSignal(object, int)
    failed = pyqtSignal(str, int)   # message, http_code (0 if no response)

    def __init__(self, url: str, timeout_s: float = 5.0):
        super().__init__()
        self._url = url
        self._timeout = timeout_s

    def run(self):
        try:
            r = requests.get(self._url, timeout=self._timeout)
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}", 0)
            return
        if r.status_code != 200:
            self.failed.emit(f"HTTP {r.status_code}: {r.text[:200]}",
                             r.status_code)
            return
        try:
            self.finished_ok.emit(r.json(), r.status_code)
        except Exception as exc:
            self.failed.emit(f"bad JSON: {exc}", r.status_code)


# ====================================================================
# Status helpers
# ====================================================================


def _protocols(row: Dict[str, Any]) -> Set[str]:
    """The protocols that the device uses: "bgp", "ospf", "isis", "dhcp"…"""
    protos = row.get("protocols") or []
    if isinstance(protos, str):
        try:
            protos = json.loads(protos)
        except Exception:
            protos = []
    if not isinstance(protos, list):
        protos = []
    # Some devices have "IS-IS" there, some "ISIS".
    names = {p.strip().lower().replace("-", "")
             for p in protos if isinstance(p, str)}
    if row.get("dhcp_mode") or row.get("dhcp_running"):
        names.add("dhcp")
    return names


def _config(row: Dict[str, Any], key: str) -> Dict[str, Any]:
    value = row.get(key)
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    return value if isinstance(value, dict) else {}


def _address(text: Any) -> str:
    """An address without its mask, always written in the same way."""
    text = str(text or "").split("/")[0].strip()
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return text


def _local_time(text: Any) -> str:
    """The server writes UTC; the user reads the time of his computer."""
    try:
        at = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return str(text or "")
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _is_state_up(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    return value.strip().lower() in UP_STATES


def _device_overall_health(row: Dict[str, Any]) -> str:
    """Bucket the device into one of: 'up' / 'partial' / 'down' / 'idle'.

    * up      — every configured protocol reports an up state
    * partial — some up, some not
    * down    — configured protocols, none up
    * idle    — nothing configured to begin with
    """
    configured = []
    up = []

    proto_to_state_keys = {
        "bgp":  ("bgp_ipv4_state", "bgp_ipv6_state"),
        "ospf": ("ospf_state",),
        "isis": ("isis_state",),
        "arp":  ("arp_status",),
        "dhcp": ("dhcp_state",),
    }
    # Always count ARP since every applied device should resolve it.
    if row.get("arp_status") or row.get("status") == "Running":
        configured.append("arp")
        if _is_state_up(row.get("arp_status")):
            up.append("arp")

    for pkey in _protocols(row):
        if pkey in proto_to_state_keys:
            configured.append(pkey)
            for sk in proto_to_state_keys[pkey]:
                if _is_state_up(row.get(sk)):
                    up.append(pkey)
                    break

    if not configured:
        return "idle"
    if len(up) == len(configured):
        return "up"
    if not up:
        return "down"
    return "partial"


def _led_color(health: str) -> QColor:
    return QColor({
        "up":      COLOR_LED_UP,
        "partial": COLOR_LED_PARTIAL,
        "down":    COLOR_LED_DOWN,
        "idle":    COLOR_LED_IDLE,
    }.get(health, COLOR_LED_IDLE))


# ====================================================================
# Port badge (bottom lane)
# ====================================================================


class _PortBadge(QGraphicsRectItem):
    """The green port pill at the bottom of each device-stack column.

    Plays the role of an IXNetwork "Test Port" — devices visually
    "plug into" it via a cable to communicate the parent-child
    relationship (this interface hosts these devices).
    """

    WIDTH = 200
    HEIGHT = 36

    def __init__(self, interface: str, device_ids: List[str]):
        super().__init__(0, 0, self.WIDTH, self.HEIGHT)
        self._interface = interface
        self._device_ids = device_ids
        self.setBrush(QBrush(QColor(COLOR_PORT_FILL)))
        self.setPen(QPen(QColor(COLOR_PORT_FILL).darker(120), 1.5))
        self.setZValue(-2)

        label = QGraphicsTextItem(self)
        label.setDefaultTextColor(QColor(COLOR_PORT_TEXT))
        label.setHtml(
            f"<div style='text-align:center'>"
            f"<b>● {interface}</b>"
            f"<br/><span style='font-size:9pt;'>{len(device_ids)} device"
            f"{'s' if len(device_ids) != 1 else ''}</span></div>"
        )
        label.setTextWidth(self.WIDTH - 8)
        # Vertical-center the label inside the rect.
        br = label.boundingRect()
        label.setPos((self.WIDTH - br.width()) / 2,
                     (self.HEIGHT - br.height()) / 2)


# ====================================================================
# Device card — protocol-stack + LED, à la IXNetwork DeviceGroup
# ====================================================================


class _DeviceCard(QGraphicsRectItem):
    """One device, rendered IXNetwork-style.

    Implementation note: we use a QGraphicsRectItem (the card itself
    *is* the background rect) with parented child items, rather than
    a QGraphicsItemGroup. Newer PyQt5 builds dropped
    `setHandlesChildEvents()` from QGraphicsItemGroup so clicks on a
    child item (text label, chip rect) wouldn't route back to the
    group for selection/drag. With a parent-rect model, children
    inherit position from the parent and events on the rect work as
    expected because the rect is the topmost interactive surface
    in its area.

    Composition (top → bottom):
      [LED]  device_name                       [x N]   ← header
      ─────────────────────────────────────────────
      ETH   eth0 / MAC                                  ← chip
      IPv4  10.0.0.1                                    ← chip
      IPv6  fd00::1                                     ← chip (if any)
      BGP   Established (v4+v6)                         ← chip
      OSPF  Full                                        ← chip
      ISIS  Up                                          ← chip
      DHCP  Leased                                      ← chip
    """

    WIDTH = 240
    HEADER_HEIGHT = 32
    CHIP_HEIGHT = 22
    CHIP_VGAP = 4
    PADDING = 8

    def __init__(self, row: Dict[str, Any], parent_tab: "TopologyTab"):
        # Compute height up front since super().__init__ needs the rect.
        chips = self._collect_chips(row)
        self._height = (
            self.HEADER_HEIGHT
            + len(chips) * (self.CHIP_HEIGHT + self.CHIP_VGAP)
            + self.PADDING
        )
        super().__init__(0, 0, self.WIDTH, self._height)
        self._row = row
        self._parent_tab = parent_tab
        self._device_id = row.get("device_id") or ""

        # Card visual — the rect is the card itself.
        self.setBrush(QBrush(QColor(COLOR_CARD_FILL)))
        self.setPen(QPen(QColor(COLOR_CARD_BORDER), 1.5))

        # Draggable / selectable; emit position changes so cables and
        # peer edges can track the move in real time. With children
        # parented to this rect, drags propagate naturally.
        self.setFlag(QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.ItemSendsScenePositionChanges, True)

        # Header divider line — parented to the rect, so it moves with us.
        sep = QGraphicsRectItem(0, self.HEADER_HEIGHT, self.WIDTH, 1, self)
        sep.setBrush(QBrush(QColor("#e5e7eb")))
        sep.setPen(QPen(Qt.NoPen))
        # Make children mouse-transparent so clicks on labels / chips
        # also count as a click on the card itself. Without this, the
        # text item over the LED could eat the press and selection
        # wouldn't toggle.
        sep.setAcceptedMouseButtons(Qt.NoButton)

        # Status LED
        health = _device_overall_health(row)
        led = QGraphicsEllipseItem(8, 10, 12, 12, self)
        led.setBrush(QBrush(_led_color(health)))
        led.setPen(QPen(QColor("#0f172a"), 0.75))
        led.setToolTip(f"Status: {health}")
        led.setAcceptedMouseButtons(Qt.NoButton)

        # Device name (header)
        name = row.get("device_name") or self._device_id or "?"
        if len(name) > 22:
            name = name[:19] + "…"
        title = QGraphicsTextItem(self)
        title.setHtml(f"<b>{name}</b>")
        title.setPos(26, 6)
        title.setAcceptedMouseButtons(Qt.NoButton)

        # Multiplicity badge (top-right) — when scale_count > 1.
        count = 1
        for k in ("scale_count", "device_count", "instances", "count"):
            v = row.get(k)
            if isinstance(v, int) and v > 1:
                count = v
                break
        if count > 1:
            badge = QGraphicsRectItem(self.WIDTH - 44, 6, 36, 20, self)
            badge.setBrush(QBrush(QColor("#1f2937")))
            badge.setPen(QPen(Qt.NoPen))
            badge.setAcceptedMouseButtons(Qt.NoButton)
            badge_text = QGraphicsTextItem(self)
            badge_text.setHtml(
                f"<span style='color:#fff;font-size:9pt;font-weight:600;'>"
                f"x{count}</span>"
            )
            br = badge_text.boundingRect()
            badge_text.setPos(
                self.WIDTH - 44 + (36 - br.width()) / 2,
                6 + (20 - br.height()) / 2,
            )
            badge_text.setAcceptedMouseButtons(Qt.NoButton)

        # Protocol chips
        y = self.HEADER_HEIGHT + 6
        cut: List[str] = []         # lines that are too long for the card
        for proto, line, is_up in chips:
            border_c, fill_idle, fill_up = CHIP_PALETTE.get(
                proto, ("#475569", "#e2e8f0", "#dcfce7")
            )
            chip = QGraphicsRectItem(
                self.PADDING, y,
                self.WIDTH - 2 * self.PADDING, self.CHIP_HEIGHT,
                self,
            )
            chip.setBrush(QBrush(QColor(fill_up if is_up else fill_idle)))
            chip.setPen(QPen(QColor(border_c), 1))
            chip.setAcceptedMouseButtons(Qt.NoButton)

            chip_label = QGraphicsTextItem(self)
            html = (f"<span style='font-size:9pt;'>"
                    f"<b style='color:{border_c}'>{proto}</b>"
                    f"&nbsp;&nbsp;%s</span>")
            chip_label.setHtml(html % line)
            over = (chip_label.boundingRect().width()
                    - (self.WIDTH - 2 * self.PADDING - 6))
            if over > 0:
                metrics = QFontMetrics(QFont(chip_label.font().family(), 9))
                chip_label.setHtml(html % metrics.elidedText(
                    line, Qt.ElideRight,
                    int(metrics.horizontalAdvance(line) - over)))
                cut.append(f"{proto} {line}")
            chip_label.setPos(self.PADDING + 6, y + 2)
            chip_label.setAcceptedMouseButtons(Qt.NoButton)

            y += self.CHIP_HEIGHT + self.CHIP_VGAP

        # Tooltip = full row summary
        self.setToolTip(
            f"{name}\n{self._device_id}\nhealth={health}\n"
            f"interface={row.get('server_interface') or row.get('interface') or '—'}"
            + "".join(f"\n{line}" for line in cut)
        )

    # ------------------------------------------------------------------
    @staticmethod
    def _collect_chips(row: Dict[str, Any]) -> List[Tuple[str, str, bool]]:
        """Build the chip list for this row: returns (proto_key,
        display_line, is_up_flag). Order is intentional — Ethernet
        first, IGP last — to mirror the OSI-style stack IXIA shows."""
        chips: List[Tuple[str, str, bool]] = []

        # ETH — always show, source of truth = MAC.
        mac = row.get("mac_address") or row.get("mac") or "—"
        iface = row.get("server_interface") or row.get("interface") or "—"
        chips.append(("ETH", f"{iface} · {mac}", True))

        # IPv4
        ipv4 = row.get("ipv4") or row.get("ipv4_address")
        if ipv4:
            mask = row.get("ipv4_mask") or row.get("subnet_mask")
            chips.append(("IPv4", f"{ipv4}{'/' + str(mask) if mask else ''}",
                          bool(row.get("arp_ipv4_resolved"))))

        # IPv6
        ipv6 = row.get("ipv6") or row.get("ipv6_address")
        if ipv6:
            chips.append(("IPv6", str(ipv6),
                          bool(row.get("arp_ipv6_resolved"))))

        proto_set = _protocols(row)
        if "bgp" in proto_set:
            v4 = row.get("bgp_ipv4_state") or "—"
            v6 = row.get("bgp_ipv6_state")
            line = f"v4: {v4}" + (f" · v6: {v6}" if v6 else "")
            chips.append(("BGP", line,
                          _is_state_up(row.get("bgp_ipv4_state"))
                          or _is_state_up(row.get("bgp_ipv6_state"))))
        if "ospf" in proto_set:
            chips.append(("OSPF", str(row.get("ospf_state") or "—"),
                          _is_state_up(row.get("ospf_state"))))
        if "isis" in proto_set:
            chips.append(("ISIS", str(row.get("isis_state") or "—"),
                          _is_state_up(row.get("isis_state"))))
        if "dhcp" in proto_set:
            chips.append(("DHCP", str(row.get("dhcp_state") or "—"),
                          _is_state_up(row.get("dhcp_state"))))

        return chips

    # ------------------------------------------------------------------
    def itemChange(self, change, value):
        # Trigger cable + edge redraw on every position change so the
        # links track in real time as the user drags.
        if change == QGraphicsItem.ItemPositionHasChanged:
            self._parent_tab._redraw_links()
        elif change == QGraphicsItem.ItemSelectedHasChanged:
            # Selection drives the right-side property panel.
            try:
                if bool(value):
                    self._parent_tab._on_card_selected(self._row)
            except Exception as _exc:
                logger.debug(f"[TOPOLOGY] selection signal failed: {_exc}")
        return super().itemChange(change, value)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        self._parent_tab._save_moved_cards()

    def mouseDoubleClickEvent(self, event):
        # After this event: while the viewer is open the picture may be drawn
        # anew, and then this card is gone.
        event.accept()
        tab, row = self._parent_tab, self._row
        QTimer.singleShot(0, lambda: tab._open_config_viewer(row))


# ====================================================================
# Right-side property panel
# ====================================================================


class _PropertyPanel(QWidget):
    """Selection-driven detail view. Lives to the right of the canvas
    so operators can poke a node and see the underlying config + last
    state transitions without leaving the tab.

    Renders three sections:
      * device metadata block (name / ID / interface / IPs)
      * per-protocol detail (peer addresses, AS, state) for each
        protocol configured on the device
      * recent state-history rows (best-effort — pulled from
        /api/device/database/devices/<id>/history when shown)
    """

    _HISTORY = "Recent transitions"

    def __init__(self, server_url_getter, parent=None):
        super().__init__(parent)
        self._server_url_getter = server_url_getter
        self.device_id = ""             # the device that is shown
        self._transitions = "Loading…"  # and its last known transitions
        self._bodies: Dict[str, QLabel] = {}    # the texts, by their titles
        self._asked = self._answered = 0        # questions for transitions
        self.setMinimumWidth(280)
        self.setMaximumWidth(420)

        v = QVBoxLayout(self)
        v.setContentsMargins(8, 8, 8, 8)

        title = QLabel("<b>Properties</b>")
        title.setStyleSheet("color: #1f2937; font-size: 13px;")
        v.addWidget(title)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        v.addWidget(self._scroll, 1)

        self._inner = QWidget()
        self._inner_layout = QVBoxLayout(self._inner)
        self._inner_layout.setContentsMargins(0, 0, 0, 0)
        self._scroll.setWidget(self._inner)

        self.show_placeholder()

    # ------------------------------------------------------------------
    def _clear(self):
        self._bodies = {}
        while self._inner_layout.count():
            item = self._inner_layout.takeAt(0)
            w = item.widget()
            if w:
                w.setParent(None)
                w.deleteLater()

    def show_placeholder(self):
        self.device_id = ""
        self._clear()
        ph = QLabel(
            "Select a device on the canvas to see its properties, "
            "protocol state, and recent state-history rows here."
        )
        ph.setWordWrap(True)
        ph.setStyleSheet("color: #6b7280; padding: 8px;")
        self._inner_layout.addWidget(ph)
        self._inner_layout.addStretch(1)

    def show_device(self, row: Dict[str, Any]):
        """Show the device. If it is the one shown already, only the texts
        that are different change: the user may be reading further down, or
        copying an address."""
        bar = self._scroll.verticalScrollBar()
        same = row.get("device_id") and row["device_id"] == self.device_id
        place = bar.value() if same else 0
        if not same:
            self.device_id = row.get("device_id") or ""
            self._transitions = "Loading…"

        # ---- Metadata block ----
        meta_html_rows = []
        for key, label in (
            ("device_name", "Name"),
            ("device_id",   "ID"),
            ("server_interface", "Server interface"),
            ("ipv4_address", "IPv4"),
            ("ipv6_address", "IPv6"),
            ("mac_address", "MAC"),
            ("loopback_ipv4", "Loopback v4"),
            ("vlan",        "VLAN"),
            ("status",      "Status"),
        ):
            v = row.get(key)
            if v in (None, ""):
                continue
            meta_html_rows.append(
                f"<tr><td style='color:#6b7280;padding:2px 8px 2px 0;'>"
                f"{label}</td><td><code>{v}</code></td></tr>"
            )
        texts = {"": "<table style='font-size:11px;'>"
                     + "".join(meta_html_rows) + "</table>"}

        # ---- Per-protocol block ----
        proto_set = _protocols(row)
        for proto in ("bgp", "ospf", "isis", "dhcp"):
            if proto in proto_set:
                texts[proto.upper()] = self._protocol_summary(proto, row)

        # ---- Recent state-history block ----
        texts[self._HISTORY] = self._transitions

        if same and list(texts) == list(self._bodies):
            # Qt leaves a label alone, with what is marked in it, when it
            # gets the text that it has.
            for title, text in texts.items():
                self._bodies[title].setText(text)
        else:
            self._clear()
            for title, text in texts.items():
                self._inner_layout.addWidget(
                    self._make_section(title, text) if title
                    else self._make_metadata(text))
            self._inner_layout.addStretch(1)
            if place:
                self._inner_layout.activate()
                self._inner.adjustSize()
                bar.setValue(place)

        # Fire off a background fetch for the history rows; refresh
        # the section in-place when it comes back.
        self._fetch_history_async(row.get("device_id") or "")

    def _make_metadata(self, content_html: str) -> QLabel:
        meta_box = QLabel(content_html)
        meta_box.setTextFormat(Qt.RichText)
        meta_box.setTextInteractionFlags(Qt.TextSelectableByMouse)
        meta_box.setWordWrap(True)
        self._bodies[""] = meta_box
        return meta_box

    def _make_section(self, title: str, content_html: str) -> QFrame:
        frame = QFrame()
        frame.setFrameShape(QFrame.StyledPanel)
        frame.setStyleSheet(
            "QFrame { background: #f9fafb; border: 1px solid #e5e7eb; "
            "border-radius: 4px; margin-top: 6px; }"
        )
        lay = QVBoxLayout(frame)
        lay.setContentsMargins(6, 4, 6, 6)
        hdr = QLabel(f"<b style='color:#1f2937;font-size:11px;'>{title}</b>")
        lay.addWidget(hdr)
        body = QLabel(content_html)
        body.setTextFormat(Qt.RichText)
        body.setWordWrap(True)
        body.setTextInteractionFlags(Qt.TextSelectableByMouse)
        body.setStyleSheet("font-size: 11px;")
        lay.addWidget(body)
        self._bodies[title] = body
        return frame

    @staticmethod
    def _protocol_summary(proto: str, row: Dict[str, Any]) -> str:
        bits: List[str] = []
        # The states are in the row, the settings in the protocol's config.
        config = _config(row, f"{proto}_config")
        row = {**row,
               "bgp_as": config.get("bgp_asn"),
               "bgp_peer_as": config.get("bgp_remote_asn"),
               "bgp_peer_ip": ", ".join(
                   str(config[k]) for k in ("bgp_neighbor_ipv4",
                                            "bgp_neighbor_ipv6")
                   if config.get(k)),
               "ospf_area": config.get("area_id"),
               "isis_system_id": (row.get("isis_system_id")
                                  or config.get("system_id"))}
        if proto == "bgp":
            for k, lbl in (
                ("bgp_ipv4_state", "v4 state"),
                ("bgp_ipv6_state", "v6 state"),
                ("bgp_as",         "Local AS"),
                ("bgp_peer_as",    "Peer AS"),
                ("bgp_peer_ip",    "Peer IP"),
                ("bgp_router_id",  "Router-ID"),
            ):
                v = row.get(k)
                if v:
                    bits.append(f"<b>{lbl}:</b> {v}")
        elif proto == "ospf":
            for k, lbl in (
                ("ospf_state",     "State"),
                ("ospf_area",      "Area"),
                ("ospf_router_id", "Router-ID"),
            ):
                v = row.get(k)
                if v:
                    bits.append(f"<b>{lbl}:</b> {v}")
        elif proto == "isis":
            for k, lbl in (
                ("isis_state",     "State"),
                ("isis_system_id", "System ID"),
                ("isis_net",       "NET"),
            ):
                v = row.get(k)
                if v:
                    bits.append(f"<b>{lbl}:</b> {v}")
        elif proto == "dhcp":
            for k, lbl in (
                ("dhcp_state",    "State"),
                ("dhcp_lease_ip", "Lease IP"),
                ("dhcp_running",  "Running"),
            ):
                v = row.get(k)
                if v not in (None, ""):
                    bits.append(f"<b>{lbl}:</b> {v}")
        return "<br/>".join(bits) if bits else "<i style='color:#6b7280;'>no state yet</i>"

    # ------------------------------------------------------------------
    def _fetch_history_async(self, device_id: str):
        if not device_id:
            self._bodies[self._HISTORY].setText(
                "<i style='color:#6b7280;'>device not yet applied</i>"
            )
            return
        url_base = self._server_url_getter()
        if not url_base:
            self._bodies[self._HISTORY].setText(
                "<i style='color:#6b7280;'>no server URL</i>"
            )
            return
        self._asked += 1
        number = self._asked

        # Tiny inline worker — same pattern as the canvas refresh.
        worker = _JsonFetchWorker(
            f"{url_base}/api/device/database/devices/{device_id}/history?limit=10",
            timeout_s=3.0,
        )

        def _show(text):
            if device_id != self.device_id or number < self._answered:
                return              # another device, or a newer answer
            self._answered = number
            self._transitions = text
            try:
                self._bodies[self._HISTORY].setText(text)
            except RuntimeError:
                pass                # the window is gone

        def _ok(payload, _code):
            rows = (payload or {}).get("history") or []
            if not rows:
                _show("<i style='color:#6b7280;'>no transitions yet</i>")
                return
            lines = []
            for r in rows[:10]:
                ts = _local_time(r.get("timestamp"))
                proto = (r.get("protocol") or "").upper()
                state = r.get("state") or ""
                lines.append(
                    f"<span style='color:#6b7280;'>{ts}</span> "
                    f"<b style='color:#1f2937;'>{proto}</b> &rarr; {state}"
                )
            _show("<br/>".join(lines))

        def _fail(_msg, code):
            _show(f"<i style='color:#dc2626;'>{fetch_problem(code)}</i>")

        worker.finished_ok.connect(_ok)
        worker.failed.connect(_fail)
        # Lifetime owned by the global keepalive registry — do NOT
        # connect finished→deleteLater (destroys the C++ QThread mid-
        # teardown → SIGABRT on PyQt5 5.15.11 + Python 3.14). See
        # utils/qthread_keepalive.py.
        try:
            from utils.qthread_keepalive import keep
            keep(worker)
        except Exception:
            pass
        self._history_worker = worker
        worker.start()


# ====================================================================
# Main tab
# ====================================================================


class TopologyTab(QWidget):
    """The Topology view — port lane + device cards + property panel."""

    LAYOUT_HIERARCHICAL = "hierarchical"
    LAYOUT_CIRCULAR     = "circular"

    def __init__(self, parent_window):
        super().__init__(parent_window)
        self._parent_window = parent_window
        self._cards: Dict[str, _DeviceCard] = {}
        self._ports: Dict[str, _PortBadge] = {}
        self._edges: List[QGraphicsPathItem] = []   # peer protocol edges
        self._cables: List[QGraphicsPathItem] = []  # device → port lines
        self._rows_cache: List[Dict[str, Any]] = []
        self._settings = QSettings("Netgen", "TopologyLayout")
        self._layout_mode = self._settings.value(
            "layout_mode", self.LAYOUT_HIERARCHICAL,
        )
        if self._layout_mode not in (self.LAYOUT_HIERARCHICAL,
                                     self.LAYOUT_CIRCULAR):
            self._layout_mode = self.LAYOUT_HIERARCHICAL
        self._rebuilding = False
        self._fetch_worker: Optional[QThread] = None
        self._fetch_url = ""        # the server of the fetch under way
        self._again = False         # refresh() was called during that fetch
        self._shown_url = ""        # the server whose devices are shown
        self._viewer_worker: Optional[QThread] = None
        self._placed: Dict[str, QPointF] = {}   # where each card was put
        self._fitted: Optional[tuple] = None    # the view after the last fit
        # Refreshes that wait until the user lets go of a card.
        self._later = QTimer(self)
        self._later.setSingleShot(True)
        self._later.timeout.connect(self.refresh)
        # SSE worker — connects on first refresh() and stays connected.
        # Live state-transition events trigger a coalesced re-fetch so
        # the canvas stays in sync without polling.
        self._sse_worker: Optional[QThread] = None
        self._sse_refresh_pending = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(6)

        # ---- Toolbar ----
        outer.addLayout(self._build_toolbar())

        # ---- Splitter: canvas | property panel ----
        self._splitter = QSplitter(Qt.Horizontal)
        outer.addWidget(self._splitter, 1)

        # Canvas — _TopologyView is a QGraphicsView subclass that
        # properly overrides wheelEvent for cursor-anchored zoom (an
        # instance-attribute monkey-patch is silently bypassed by Qt's
        # C++ virtual dispatch).
        self._scene = QGraphicsScene(self)
        self._scene.setBackgroundBrush(QBrush(QColor(COLOR_BG)))
        self._scene.setSceneRect(-3000, -3000, 6000, 6000)
        self._view = _TopologyView(self._scene)
        self._view.setRenderHint(QPainter.Antialiasing, True)
        self._view.setDragMode(QGraphicsView.ScrollHandDrag)
        self._view.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._view.setStyleSheet(
            "QGraphicsView { background: " + COLOR_BG +
            "; border: 1px solid #d1d5db; }"
        )
        self._splitter.addWidget(self._view)

        # Property panel
        self._panel = _PropertyPanel(self._rows_url, self)
        self._panel.setStyleSheet(
            "QWidget { background: #ffffff; border-left: 1px solid #e5e7eb; }"
        )
        self._splitter.addWidget(self._panel)
        self._splitter.setStretchFactor(0, 3)
        self._splitter.setStretchFactor(1, 1)
        self._splitter.setSizes([900, 320])

        # Hint footer
        hint = QLabel(
            "Drag empty canvas to pan · drag a card to reposition · "
            "click to inspect · double-click to view full config · "
            "scroll wheel (or +/- buttons) to zoom."
        )
        hint.setStyleSheet("color: #6b7280; font-size: 11px;")
        # Beside the legend, and in two lines where there is no room: a row
        # of buttons and texts in one line made the whole window wider than
        # a laptop's screen.
        hint.setWordWrap(True)
        footer = QHBoxLayout()
        footer.setSpacing(16)
        footer.addWidget(self._build_legend())
        footer.addWidget(hint, 1)
        outer.addLayout(footer)

    # ------------------------------------------------------------------
    def _build_toolbar(self) -> QHBoxLayout:
        toolbar = QHBoxLayout()
        self._refresh_btn = QPushButton("Refresh")
        self._refresh_btn.clicked.connect(self.refresh)
        toolbar.addWidget(self._refresh_btn)

        self._relayout_btn = QPushButton("Reset layout")
        self._relayout_btn.setToolTip(
            "Clear saved positions and re-run the current layout algorithm."
        )
        self._relayout_btn.clicked.connect(self._reset_layout)
        toolbar.addWidget(self._relayout_btn)

        # Zoom controls — fallback for hosts where the wheel is bound
        # to something else (touchpads in scroll-only mode, etc.).
        zoom_in_btn = QPushButton("+")
        zoom_in_btn.setFixedWidth(28)
        zoom_in_btn.setToolTip("Zoom in")
        zoom_in_btn.clicked.connect(lambda: self._view.zoom_in())
        toolbar.addWidget(zoom_in_btn)

        zoom_out_btn = QPushButton("−")
        zoom_out_btn.setFixedWidth(28)
        zoom_out_btn.setToolTip("Zoom out")
        zoom_out_btn.clicked.connect(lambda: self._view.zoom_out())
        toolbar.addWidget(zoom_out_btn)

        zoom_fit_btn = QPushButton("Fit")
        zoom_fit_btn.setFixedWidth(40)
        zoom_fit_btn.setToolTip("Fit all devices in view")
        zoom_fit_btn.clicked.connect(self._zoom_fit)
        toolbar.addWidget(zoom_fit_btn)

        toolbar.addWidget(QLabel("Layout:"))
        self._layout_combo = QComboBox()
        self._layout_combo.addItem("Hierarchical (port-based)", self.LAYOUT_HIERARCHICAL)
        self._layout_combo.addItem("Circular", self.LAYOUT_CIRCULAR)
        idx = self._layout_combo.findData(self._layout_mode)
        if idx >= 0:
            self._layout_combo.setCurrentIndex(idx)
        self._layout_combo.currentIndexChanged.connect(self._on_layout_changed)
        toolbar.addWidget(self._layout_combo)

        self._info_label = StatusLine()
        self._info_label.setText("No devices loaded.")
        self._info_label.setStyleSheet("color: #6b7280; font-size: 11px;")
        toolbar.addWidget(self._info_label, 1)
        return toolbar

    @staticmethod
    def _build_legend() -> QLabel:
        legend = QLabel(
            "<span style='color:#16a34a;'>●</span> up &nbsp;"
            "<span style='color:#d97706;'>●</span> partial &nbsp;"
            "<span style='color:#dc2626;'>●</span> down &nbsp;"
            "<span style='color:#94a3b8;'>●</span> idle &nbsp;|&nbsp; "
            "<span style='color:#16a34a;'>━</span> cable &nbsp;"
            "<span style='color:#6b7280;'>━</span> BGP &nbsp;"
            "<span style='color:#7c3aed;'>┄</span> OSPF &nbsp;"
            "<span style='color:#0891b2;'>┄</span> IS-IS"
        )
        legend.setTextFormat(Qt.RichText)
        return legend

    # ------------------------------------------------------------------
    # Server-URL resolver, refresh, and dangling-handle-safe finish hook
    # ------------------------------------------------------------------
    def _get_server_url(self) -> Optional[str]:
        return chosen_server(self._parent_window)

    def _rows_url(self) -> Optional[str]:
        """The server whose devices are shown. After a click on another
        server that is not the chosen one until its answer is there."""
        return self._shown_url or self._get_server_url()

    def showEvent(self, event):
        super().showEvent(event)
        # Live changes were not followed while the tab was hidden.
        QTimer.singleShot(0, self.refresh)

    def _card_held(self) -> bool:
        """Is the user dragging a card? A new picture would put it back."""
        return isinstance(self._scene.mouseGrabberItem(), _DeviceCard)

    def refresh(self):
        url = self._get_server_url()
        if not url:
            self._show_no_server()
            return
        self._view.set_message("")
        if self._fetch_worker is not None:
            self._again = True
            return
        if self._card_held():
            self._later.start(300)
            return
        self._fetch_url = url
        self._say("loading…")
        self._refresh_btn.setEnabled(False)

        worker = _JsonFetchWorker(f"{url}/api/device/database/devices", timeout_s=5.0)
        worker.finished_ok.connect(self._on_refresh_ok)
        worker.failed.connect(self._on_refresh_failed)
        worker.finished.connect(self._on_worker_finished)
        self._fetch_worker = worker
        worker.start()

    def _show_no_server(self) -> None:
        if self._shown_url:
            # The devices are those of a server that is not chosen any more.
            self._shown_url = ""
            self._stop_sse_worker()
            self._rows_cache = []
            self._rebuild([])
        text = no_server_text(self._parent_window)
        self._info_label.setText(text)
        self._view.set_message(text)

    def _on_worker_finished(self):
        try:
            self._refresh_btn.setEnabled(True)
        except Exception:
            pass
        # Clear the guard only. Do NOT deleteLater() here — see
        # _on_worker_finished in l2_emulation_tab.py for why (QThread
        # teardown race → SIGABRT). The global keepalive registry owns
        # the worker's lifetime and trims it safely >30s after finish.
        self._fetch_worker = None
        if self._again:
            self._again = False
            self.refresh()

    def _say(self, text: str, more: str = "") -> None:
        """The status line, with the server it is about."""
        self._info_label.setText(
            f"{server_name(self._parent_window, self._fetch_url)}: {text}",
            more)

    def _on_refresh_ok(self, payload, _code: int):
        if self._fetch_url != self._get_server_url():
            self.refresh()      # another server was chosen meanwhile
            return
        if self._card_held():
            self._later.start(300)
            return
        rows = (payload or {}).get("devices") or []
        self._rows_cache = rows
        same = self._shown_url == self._fetch_url
        self._shown_url = self._fetch_url
        self._rebuild(rows, fit=not same)
        self._say(
            f"{len(rows)} device(s) · {len(self._edges)} peering(s) · "
            f"{len(self._ports)} port(s)"
        )
        # Spin up the SSE worker once we know the server URL works.
        # Live state-transition events will trigger a coalesced refresh
        # of the canvas so LED colours and chip backgrounds stay current
        # without operator intervention.
        self._ensure_sse_worker()

    def _on_refresh_failed(self, msg: str, http_code: int):
        if self._fetch_url != self._get_server_url():
            self.refresh()
            return
        if self._shown_url != self._fetch_url:
            # The devices are still those of the server shown before.
            self._shown_url = self._fetch_url
            self._stop_sse_worker()
            self._rows_cache = []
            self._rebuild([])
        self._say(f"{fetch_problem(http_code)} Press Refresh to try again.",
                  msg)

    # ------------------------------------------------------------------
    # SSE live-updates
    # ------------------------------------------------------------------
    def _ensure_sse_worker(self):
        """Start the SSE consumer if not already running. Reused across
        refresh() calls so we don't pile up multiple workers if the
        operator clicks Refresh repeatedly. One that listens to another
        server than the one shown is replaced."""
        url = f"{self._shown_url}/api/events/stream"
        try:
            if (self._sse_worker is not None and self._sse_worker.isRunning()
                    and self._sse_worker._url == url):
                return
        except RuntimeError:
            pass
        self._stop_sse_worker()
        try:
            from utils.sse_client import SSEWorker
        except Exception as exc:
            logger.debug(f"[TOPOLOGY] SSE client unavailable: {exc}")
            return
        worker = SSEWorker(url)
        worker.event.connect(self._on_sse_event)
        worker.disconnected.connect(self._on_sse_disconnected)
        # No finished→deleteLater (QThread teardown race → SIGABRT).
        # Global keepalive owns lifetime. See utils/qthread_keepalive.py.
        try:
            from utils.qthread_keepalive import keep
            keep(worker)
        except Exception:
            pass
        self._sse_worker = worker
        worker.start()
        logger.debug("[TOPOLOGY] SSE worker started")

    def _stop_sse_worker(self) -> Optional[QThread]:
        """Tell the SSE consumer to end, and return it."""
        worker, self._sse_worker = self._sse_worker, None
        if worker is not None:
            try:
                worker.event.disconnect(self._on_sse_event)
                worker.stop()
            except (RuntimeError, TypeError):
                pass
        return worker

    def _on_sse_event(self, event_type: str, payload: dict):
        """Handle one event from the SSE stream.

        Today we only care about `state_transition`. Multiple events
        in quick succession (e.g. a fabric-wide BGP flap touches every
        device) coalesce into a single refresh via QTimer.singleShot
        so we don't slam the server with one /devices call per neighbor.
        """
        # Opening the tab refreshes it, so nothing to do while it is hidden.
        if event_type != "state_transition" or not self.isVisible():
            return
        if self._sse_refresh_pending:
            return
        self._sse_refresh_pending = True

        def _fire():
            self._sse_refresh_pending = False
            try:
                if self.isVisible():
                    self.refresh()
            except Exception as exc:
                logger.debug(f"[TOPOLOGY] SSE-triggered refresh failed: {exc}")

        QTimer.singleShot(750, _fire)   # tight window — feels live, not noisy

    def _on_sse_disconnected(self, reason: str):
        # SSEWorker auto-reconnects in its run loop; we just leave a
        # breadcrumb in the info label so the operator sees that live
        # updates lapsed and will resume.
        logger.debug(f"[TOPOLOGY] SSE disconnect: {reason}")

    # ------------------------------------------------------------------
    # Render
    # ------------------------------------------------------------------
    def _view_now(self) -> tuple:
        return (self._view.transform().m11(),
                self._view.horizontalScrollBar().value(),
                self._view.verticalScrollBar().value())

    def _rebuild(self, rows: List[Dict[str, Any]], fit: bool = True):
        """Draw everything anew. The chosen devices stay chosen. Without
        `fit` the zoom and the place stay too, while a device of before is
        still there."""
        before = set(self._cards)
        chosen = [d for d, c in self._cards.items() if c.isSelected()]
        moved_view = self._fitted != self._view_now()
        self._rebuilding = True
        try:
            self._cards.clear()
            self._ports.clear()
            self._edges.clear()
            self._cables.clear()
            self._scene.clear()
            self._placed.clear()

            # Create cards
            for row in rows:
                card = _DeviceCard(row, self)
                self._scene.addItem(card)
                did = row.get("device_id") or ""
                if did:
                    self._cards[did] = card

            # Layout
            if self._layout_mode == self.LAYOUT_HIERARCHICAL:
                self._layout_hierarchical(rows)
            else:
                self._layout_circular(rows)

            self._placed = {d: c.pos() for d, c in self._cards.items()}

            # Peer protocol edges between cards
            self._infer_peer_edges(rows)
            for did in chosen:
                if did in self._cards:
                    self._cards[did].setSelected(True)
        finally:
            self._rebuilding = False

        shown = self._cards.get(self._panel.device_id)
        if shown is not None:
            self._panel.show_device(shown._row)
        else:
            self._panel.show_placeholder()
        self._redraw_links()
        # Every card can be reached by scrolling, also with 30 on a port.
        self._scene.setSceneRect(self._scene.sceneRect().united(
            self._scene.itemsBoundingRect().adjusted(-600, -600, 600, 600)))
        now = self._cards.keys()
        if not fit and before & now and (moved_view or not now - before):
            return
        self._zoom_fit()

    # ------------------------------------------------------------------
    # Layout algorithms
    # ------------------------------------------------------------------
    def _put_dragged_cards(self) -> Dict[str, _DeviceCard]:
        """Put the cards that the user has dragged where he left them. The
        others keep clear of these: their places change when a device comes
        or goes."""
        dragged = {}
        for did, card in self._cards.items():
            stored = self._read_pos_setting(did)
            if stored is not None:
                card.setPos(*stored)
                dragged[did] = card
        return dragged

    @staticmethod
    def _covered(card: _DeviceCard, others) -> List[_DeviceCard]:
        """Those of the others that this card would lie on."""
        rect = card.sceneBoundingRect()
        return [c for c in others if rect.intersects(c.sceneBoundingRect())]

    def _layout_hierarchical(self, rows: List[Dict[str, Any]]):
        """Group cards by server-side interface, render a port badge
        per interface at y=PORT_Y, stack cards vertically above each
        port column. Width auto-scales with the largest column."""
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for row in rows:
            iface = (
                row.get("server_interface")
                or row.get("interface")
                or "(unbound)"
            )
            groups.setdefault(str(iface), []).append(row)

        # Sort columns alphabetically — predictable ordering
        col_keys = sorted(groups.keys())

        PORT_Y = 60                 # ports near the top, cards below
        CARD_TOP = PORT_Y + 80
        COL_GAP = 50

        dragged = self._put_dragged_cards()

        # Each column width = max(port width, card width)
        col_width = max(_PortBadge.WIDTH, _DeviceCard.WIDTH)
        for idx, key in enumerate(col_keys):
            x = idx * (col_width + COL_GAP)
            members = groups[key]

            # Port badge
            port = _PortBadge(key, [m.get("device_id", "") for m in members])
            port.setPos(x + (col_width - _PortBadge.WIDTH) / 2, PORT_Y)
            self._scene.addItem(port)
            self._ports[key] = port

            # Stack cards vertically above the port
            y = CARD_TOP
            for row in members:
                did = row.get("device_id") or ""
                card = self._cards.get(did)
                if not card:
                    continue
                if did not in dragged:
                    # Stagger cards downward as the column grows
                    card.setPos(
                        x + (col_width - _DeviceCard.WIDTH) / 2, y)
                    while below := self._covered(card, dragged.values()):
                        y = max(c.y() + c._height for c in below) + 30
                        card.setY(y)
                y += card._height + 30      # each has its own height

    def _layout_circular(self, rows: List[Dict[str, Any]]):
        n = len(rows)
        if n == 0:
            return
        radius = max(240, 90 * n)
        dragged = self._put_dragged_cards()
        for i, row in enumerate(rows):
            did = row.get("device_id") or ""
            card = self._cards.get(did)
            if not card:
                continue
            if did in dragged:
                continue
            if n == 1:
                card.setPos(0, 0)
                continue
            angle, away = (2 * math.pi * i) / n, radius
            card.setPos(away * math.cos(angle), away * math.sin(angle))
            while self._covered(card, dragged.values()):
                away += 40
                card.setPos(away * math.cos(angle), away * math.sin(angle))

    def _read_pos_setting(self, device_id: str) -> Optional[Tuple[float, float]]:
        """Defensive QSettings reader — see commit notes; QSettings
        round-trips lists differently across backends and `isinstance`
        gating loses saved layouts on some PyQt5 builds."""
        if not device_id:
            return None
        # Not the older "pos/": that has the place of every card, also of
        # those that nobody moved, and a new device was drawn over them.
        key = f"moved/{self._layout_mode}/{device_id}"
        try:
            raw = self._settings.value(key, None)
        except Exception:
            return None
        if raw is None:
            return None
        try:
            if hasattr(raw, "toList"):
                raw = raw.toList()
        except Exception:
            return None
        if isinstance(raw, str):
            raw = [p.strip() for p in raw.split(",") if p.strip()]
        try:
            seq = list(raw)
        except TypeError:
            return None
        if len(seq) != 2:
            return None
        try:
            return (float(seq[0]), float(seq[1]))
        except (TypeError, ValueError):
            return None

    # ------------------------------------------------------------------
    # Edge / cable rendering
    # ------------------------------------------------------------------
    def _infer_peer_edges(self, rows: List[Dict[str, Any]]):
        """Same address-match heuristic as the previous implementation —
        find peer addresses on each row that match another row's local
        IP, draw an edge per (a, b, protocol) tuple. Edges are deduped
        by sorted (a, b) so reciprocal entries collapse into one line."""
        addr_to_did: Dict[str, str] = {}
        for row in rows:
            did = row.get("device_id") or ""
            for key in ("ipv4", "ipv4_address", "ipv6", "ipv6_address",
                        "loopback_ipv4", "loopback_ipv6"):
                v = row.get(key)
                if v and isinstance(v, str):
                    addr_to_did[_address(v)] = did

        pairs: Dict[Tuple[str, str], List[str]] = {}

        def _add(a: str, b: str, proto: str):
            if not a or not b or a == b:
                return
            k = tuple(sorted([a, b]))
            pairs.setdefault(k, [])
            if proto not in pairs[k]:
                pairs[k].append(proto)

        for row in rows:
            src = row.get("device_id") or ""
            if not src:
                continue
            if "bgp" in _protocols(row):
                config = _config(row, "bgp_config")
                for key in ("bgp_neighbor_ipv4", "bgp_neighbor_ipv6"):
                    for ip in str(config.get(key) or "").split(","):
                        _add(src, addr_to_did.get(_address(ip)), "bgp")
            for nb_key in ("bgp_neighbors", "bgp_peers"):
                v = row.get(nb_key)
                if isinstance(v, str):
                    try:
                        v = json.loads(v)
                    except Exception:
                        v = []
                if isinstance(v, list):
                    for nb in v:
                        ip = None
                        if isinstance(nb, dict):
                            ip = nb.get("peer_ip") or nb.get("neighbor_ip") or nb.get("ip")
                        elif isinstance(nb, str):
                            ip = nb
                        if ip:
                            dst = addr_to_did.get(_address(ip))
                            if dst:
                                _add(src, dst, "bgp")
            for k, proto in (("ospf_neighbors", "ospf"),
                             ("isis_neighbors", "isis")):
                v = row.get(k)
                if isinstance(v, str):
                    try:
                        v = json.loads(v)
                    except Exception:
                        v = []
                if isinstance(v, list):
                    for nb in v:
                        ip = None
                        if isinstance(nb, dict):
                            ip = nb.get("ip") or nb.get("address") or nb.get("neighbor_ip")
                        elif isinstance(nb, str):
                            ip = nb
                        if ip:
                            dst = addr_to_did.get(_address(ip))
                            if dst:
                                _add(src, dst, proto)

        proto_color = {
            "bgp":  QColor("#6b7280"),
            "ospf": QColor("#7c3aed"),
            "isis": QColor("#0891b2"),
        }
        for (a, b), protos in pairs.items():
            for i, proto in enumerate(protos):
                edge = QGraphicsPathItem()
                pen = QPen(proto_color.get(proto, QColor("#888")), 2)
                if proto != "bgp":
                    pen.setStyle(Qt.DashLine)
                edge.setPen(pen)
                edge.setZValue(-1)
                edge.setData(0, ("peer", a, b, i))
                self._scene.addItem(edge)
                self._edges.append(edge)

    def _redraw_links(self):
        """Redraw both peer-edges and device→port cables. Re-entrancy-
        guarded so the in-flight tear-down inside _rebuild can't call
        through to a half-populated cache."""
        if getattr(self, "_rebuilding", False):
            return

        # Peer-edges between cards
        for edge in self._edges:
            meta = edge.data(0)
            if not meta or len(meta) != 4:
                continue
            _, a, b, off = meta
            na = self._cards.get(a)
            nb = self._cards.get(b)
            if not na or not nb:
                continue
            ca = na.pos() + QPointF(_DeviceCard.WIDTH / 2, na._height / 2)
            cb = nb.pos() + QPointF(_DeviceCard.WIDTH / 2, nb._height / 2)
            dx, dy = cb.x() - ca.x(), cb.y() - ca.y()
            d = math.hypot(dx, dy) or 1.0
            px = -dy / d * (8 * off)
            py = dx / d * (8 * off)
            path = QPainterPath(QPointF(ca.x() + px, ca.y() + py))
            path.lineTo(QPointF(cb.x() + px, cb.y() + py))
            edge.setPath(path)

        # Device → port cables
        # We rebuild cables fresh on each redraw call rather than
        # tracking them as items, because the membership can change
        # when the user drags a card between columns (visually).
        for cable in self._cables:
            try:
                self._scene.removeItem(cable)
            except Exception:
                pass
        self._cables.clear()

        if self._layout_mode != self.LAYOUT_HIERARCHICAL:
            return

        # Re-derive each card → port linkage from the original row data
        for row in self._rows_cache:
            did = row.get("device_id") or ""
            iface = (row.get("server_interface")
                     or row.get("interface")
                     or "(unbound)")
            card = self._cards.get(did)
            port = self._ports.get(str(iface))
            if not card or not port:
                continue
            top = card.pos() + QPointF(_DeviceCard.WIDTH / 2, card._height)
            bottom = port.pos() + QPointF(_PortBadge.WIDTH / 2, 0)
            path = QPainterPath(top)
            # Subtle S-curve via cubic so cables look like cables.
            ctrl1 = QPointF(top.x(), (top.y() + bottom.y()) / 2)
            ctrl2 = QPointF(bottom.x(), (top.y() + bottom.y()) / 2)
            path.cubicTo(ctrl1, ctrl2, bottom)
            cable = QGraphicsPathItem(path)
            pen = QPen(QColor(COLOR_CABLE), 3)
            pen.setCapStyle(Qt.RoundCap)
            cable.setPen(pen)
            cable.setZValue(-3)
            self._scene.addItem(cable)
            self._cables.append(cable)

    # ------------------------------------------------------------------
    # Selection / property-panel hook
    # ------------------------------------------------------------------
    def _on_card_selected(self, row: Dict[str, Any]):
        if self._rebuilding:
            return
        try:
            self._panel.show_device(row)
        except Exception as exc:
            logger.debug(f"[TOPOLOGY] panel update failed: {exc}")

    # ------------------------------------------------------------------
    # Layout-mode toggle / reset / persistence
    # ------------------------------------------------------------------
    def _zoom_fit(self):
        """Reset zoom + scroll so every card is visible."""
        rect = self._scene.itemsBoundingRect()
        if rect.isEmpty():
            return
        # zoom_reset() returns scale to 1.0, then fitInView rescales.
        self._view.zoom_reset()
        self._view.fitInView(rect.adjusted(-60, -60, 60, 60), Qt.KeepAspectRatio)
        # fitInView sets the transform directly; sync our _current_scale
        # so subsequent +/- still clamp sensibly.
        self._view._current_scale = self._view.transform().m11()
        self._fitted = self._view_now()

    def _on_layout_changed(self, _idx: int):
        new_mode = self._layout_combo.currentData()
        if new_mode not in (self.LAYOUT_HIERARCHICAL, self.LAYOUT_CIRCULAR):
            return
        if new_mode == self._layout_mode:
            return
        self._layout_mode = new_mode
        self._settings.setValue("layout_mode", new_mode)
        if self._rows_cache:
            self._rebuild(self._rows_cache)

    def _reset_layout(self):
        try:
            self._settings.beginGroup(f"moved/{self._layout_mode}")
            for k in self._settings.allKeys():
                self._settings.remove(k)
            self._settings.endGroup()
        except Exception as exc:
            logger.debug(f"[TOPOLOGY] reset clear failed: {exc}")
        if self._rows_cache:
            self._rebuild(self._rows_cache)

    def _save_moved_cards(self):
        """Keep the places of the cards that the user has dragged, for the
        next picture and the next start."""
        for did, card in self._cards.items():
            pos = card.pos()
            if pos != self._placed.get(did):
                self._placed[did] = pos
                self._settings.setValue(
                    f"moved/{self._layout_mode}/{did}", [pos.x(), pos.y()])

    def save_layout(self):
        """Persist the layout-mode; the places are saved when a card is
        dropped. Called from main_window on close. Also tears down the SSE
        worker so the GUI close doesn't leave a thread orphaned on a
        half-open HTTP socket."""
        self._later.stop()
        try:
            worker = self._stop_sse_worker()
            if worker is not None and worker.isRunning():
                worker.wait(1000)
        except Exception as exc:
            logger.debug(f"[TOPOLOGY] SSE worker shutdown failed: {exc}")
        try:
            self._settings.setValue("layout_mode", self._layout_mode)
        except Exception as exc:
            logger.debug(f"[TOPOLOGY] save_layout: {exc}")

    # ------------------------------------------------------------------
    # Hook back into the Devices-tab config viewer
    # ------------------------------------------------------------------
    def _open_config_viewer(self, row: Dict[str, Any]):
        """Ask the server for all of the device, then show it. Without an
        answer the viewer shows what is known here."""
        device_id = row.get("device_id") or ""
        if not device_id or self._viewer_worker is not None:
            return
        url = self._rows_url()
        if not url:
            self._show_config(row, row)
            return
        before = self._info_label.text()
        waiting = f"Loading {row.get('device_name') or device_id}…"
        self._info_label.setText(waiting)
        worker = _JsonFetchWorker(
            f"{url}/api/device/database/devices/{device_id}", timeout_s=3.0)

        def _done(payload):
            self._viewer_worker = None
            if self._info_label.text() == waiting:
                self._info_label.setText(before)
            if self.isVisible():
                self._show_config(row, payload)

        worker.finished_ok.connect(lambda payload, _code: _done(payload))
        worker.failed.connect(lambda _msg, _code: _done(row))
        try:
            from utils.qthread_keepalive import keep
            keep(worker)
        except Exception:
            pass
        self._viewer_worker = worker
        worker.start()

    def _show_config(self, row: Dict[str, Any], payload: Dict[str, Any]):
        try:
            from widgets.devices_tab import _DeviceConfigViewerDialog
        except Exception as exc:
            logger.debug(f"[TOPOLOGY] viewer import failed: {exc}")
            return
        # The viewer can take the mouse before the card hears that the button
        # is up, and the picture would wait for that.
        held = self._scene.mouseGrabberItem()
        if held is not None:
            held.ungrabMouse()
        device_id = row.get("device_id") or ""
        dlg = _DeviceConfigViewerDialog(
            self, row.get("device_name") or device_id, device_id, payload)
        dlg.exec_()
