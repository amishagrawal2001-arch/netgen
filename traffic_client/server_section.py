#server_section.py#
import logging
import re

import requests

logger = logging.getLogger(__name__)
from PyQt5.QtWidgets import (
    QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QTableWidget, QStackedWidget, QSpinBox,
    QTableWidgetItem, QDialog, QFormLayout, QLineEdit, QComboBox, QDialogButtonBox, QWidget,
    QHeaderView, QRadioButton, QGroupBox, QGridLayout, QTabWidget, QScrollArea, QCheckBox,
    QInputDialog, QSplitter, QAction, QMenu, QAbstractItemView, QSizePolicy, QTreeWidget,
    QTreeWidgetItem, QTextEdit, QSpacerItem, QFileDialog, QMessageBox,
    QApplication, QFrame, QStyle, QStyledItemDelegate
)
from PyQt5.QtGui import QIcon, QPainter, QPixmap, QColor, QFont, QPolygonF
from PyQt5.QtCore import QItemSelectionModel, QModelIndex, QPointF, QRectF, Qt, QSize, QTimer


from utils.qicon_loader import qicon, r_icon
from utils.server_errors import body_reason, response_reason
from traffic_client import port_mtu
from utils.pcap import settings_of
from utils.stream_hints import duration_of, rate_of
from utils.stream_ports import rx_of, why_no_loss
from utils.table_filter_bar import make_filter_line
from utils.table_look import ROW_HEIGHT, add_line, set_table_look
from widgets import server_console


class _ServerTree(QTreeWidget):
    """A selected row has one colour from its arrow to its end, and the arrow
    and the name of the server are white on it. Each system draws the arrow
    in its own way, some of them dark on the blue."""

    SELECTED, TEXT = "#2563eb", "#111827"

    def drawBranches(self, painter, rect, index):
        selected = self.selectionModel().isSelected(index)
        if selected:
            painter.fillRect(rect, QColor(self.SELECTED))
        if not self.model().hasChildren(index):
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#ffffff" if selected else "#4b5563"))
        painter.translate(QRectF(rect).center())
        if self.isExpanded(index):
            painter.rotate(90)
        painter.drawPolygon(QPolygonF([
            QPointF(-2.5, -4.5), QPointF(-2.5, 4.5), QPointF(3.5, 0)]))
        painter.restore()

    def selectionChanged(self, selected, deselected):
        super().selectionChanged(selected, deselected)
        for server in map(self.topLevelItem, range(self.topLevelItemCount())):
            cell = self.itemWidget(server, 0)
            name = cell and cell.findChild(QLabel, "serverName")
            if name:
                self.colour_name(name, self.selectionModel().isSelected(
                    self.indexFromItem(server)))    # the item learns it later

    def colour_name(self, name, selected=False):
        name.setStyleSheet(f"color: {'#ffffff' if selected else self.TEXT};")


class _AddressDelegate(QStyledItemDelegate):
    """Shows a server's address without "http://", and in a narrow column also
    without the usual port, so that the part that differs is seen: two servers
    were both "lab-r...:5050". The item keeps the whole address."""

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        option.text = option.text.split("://")[-1]
        option.textElideMode = Qt.ElideMiddle
        style = option.widget.style() if option.widget else QApplication.style()
        room = option.rect.width() - 2 * (
            style.pixelMetric(QStyle.PM_FocusFrameHMargin, option, option.widget) + 1)
        if option.rect.isValid() and option.fontMetrics.horizontalAdvance(option.text) > room:
            option.text = re.sub(r":5050$", "", option.text)


# For the list of ports: seconds to reach a server, and seconds for its answer.
# One that is away is known at once. One that is busy, or behind a slow VPN,
# can need several seconds, and without its ports nothing can be done with it.
PORT_LIST_TIMEOUT = (3, 15)


def _is_internal_iface(name: str) -> bool:
    """True for kernel-internal interfaces that should never appear in
    the TG / Interface picker. Mirrors the server-side filter in
    run_tgen_server.get_interfaces(); kept client-side too so older
    servers that haven't been upgraded with the filter don't leak
    these into the UI.

    Currently rejects:
      * vrf-<id>  — per-device VRF masters from FRRDockerManager._create_vrf
                    (devices are configured on the parent NIC / VLAN
                     subif, not the VRF iface itself)
    The list is intentionally narrow; the server is the source of
    truth for the broader filter set (vlan*, docker, br-, veth, etc.).
    """
    if not name:
        return False
    return name.startswith("vrf-")


def _filter_internal_ifaces(ifaces):
    """Drop entries flagged by _is_internal_iface; tolerant of the
    server returning either a list of dicts or a list of strings."""
    if not ifaces:
        return ifaces
    out = []
    for ent in ifaces:
        if isinstance(ent, dict):
            if _is_internal_iface(ent.get("name", "")):
                continue
        elif isinstance(ent, str):
            if _is_internal_iface(ent):
                continue
        out.append(ent)
    return out


def _make_enabled_cell(initial_state: bool):
    """Build a centred QCheckBox inside a container suitable for a QTableWidget cell.

    Returns (container_widget, checkbox) so callers can wire signals on the checkbox
    while installing the container via setCellWidget. A bare QCheckBox sits flush-left
    in a cell, which looks unprofessional; the wrapper centres it instead.
    """
    container = QWidget()
    layout = QHBoxLayout(container)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setAlignment(Qt.AlignCenter)
    checkbox = QCheckBox()
    checkbox.blockSignals(True)
    checkbox.setChecked(bool(initial_state))
    checkbox.blockSignals(False)
    layout.addWidget(checkbox)
    return container, checkbox


def _read_enabled_cell(cell_widget) -> bool:
    """Read the on/off state of an Enabled cell, tolerating both the new
    QCheckBox-in-container layout and any legacy QComboBox cells."""
    if cell_widget is None:
        return False
    # New layout: QWidget container holding a QCheckBox
    checkbox = cell_widget.findChild(QCheckBox) if hasattr(cell_widget, "findChild") else None
    if checkbox is not None:
        return checkbox.isChecked()
    # Legacy layout: bare QComboBox with Yes/No
    if isinstance(cell_widget, QComboBox):
        return cell_widget.currentText().strip().lower() in ("yes", "true", "1")
    return False


class TrafficGenClientServerSection():
    def setup_server_section(self):
        """Set up the server management section.

        Wrapped in a QTabWidget with a single "TGEN" tab so the visual
        treatment exactly matches the Streams/Devices QTabWidget on the
        right side of the top split — same tab header chrome, same pane
        border, same flat-tab styling. Without this, the left side
        used a QGroupBox (title embedded in the border) while the right
        side used real tabs, and the two sections never quite looked
        like siblings no matter how much we tweaked the internals.
        """
        # The outer container exposed to the rest of the app is now a
        # QTabWidget, but we keep `self.server_group` pointing to the
        # inner content widget so existing code that references
        # `server_group.setLayout(...)` or similar keeps working.
        self.server_tab_widget = QTabWidget()
        self.server_tab_widget.tabBar().setExpanding(False)
        # Same flat-tab stylesheet as the Streams/Devices side
        # (traffic_client/main.py) — keep the two in sync.
        self.server_tab_widget.setStyleSheet("""
            QTabWidget::pane {
                border: 1px solid #cbd5e1;
                border-radius: 4px;
                background-color: #ffffff;
                top: -1px;
            }
            QTabBar::tab {
                background-color: transparent;
                color: #6b7280;
                border: none;
                padding: 6px 18px;
                margin-right: 2px;
                font-weight: 600;
                font-size: 12px;
            }
            QTabBar::tab:selected {
                color: #1d4ed8;
                border-bottom: 3px solid #2563eb;
                background-color: transparent;
            }
        """)
        self.server_group = QWidget()  # inner content widget
        self.server_tab_widget.addTab(self.server_group, "TGEN")
        layout = QVBoxLayout()

        # Match the streams_tab layout: tight margins + minimal spacing
        # so the tree and the action row read as one continuous panel,
        # not "table on top, buttons in their own little section
        # below." This was the real visual gap between left and right —
        # all the button-style unification in the world didn't help
        # while the parent layout still inserted a 10px gap above the
        # action row.
        layout.setSpacing(2)
        layout.setContentsMargins(2, 2, 2, 2)

        # Server Tree Section
        port_filter_line, self._port_filter_input = make_filter_line(
            "Port / server …",
            "Shows the ports with this text in their name, and all ports of a "
            "server with it in its name or address."
        )
        self._port_filter_input.textChanged.connect(self._filter_ports)
        self._open_before_filter = None     # addresses, while there is a filter
        add_line(layout, port_filter_line)

        self.server_tree = _ServerTree()
        self.server_tree.setColumnCount(3)
        self.server_tree.setHeaderLabels(["TG ID/Interface", "Address", "Select"])
        self.server_tree.headerItem().setToolTip(
            2, "Tick a server to see its streams, and its ports in the statistics.")

        # Set header resize modes
        header = self.server_tree.header()
        header.setSectionResizeMode(0, QHeaderView.Fixed)  # TG ID - fixed width
        header.setSectionResizeMode(1, QHeaderView.Stretch)  # Server Address - stretch to fill
        header.setSectionResizeMode(2, QHeaderView.Fixed)  # Selected - fixed width
        header.setMinimumSectionSize(30)  # Allow columns to be as small as 30px (for checkbox visibility)
        
        header.setStretchLastSection(False)

        # Enable extended selection for multiple ports using Ctrl/Command
        self.server_tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        
        # Table/Tree improvements for professional appearance
        self.server_tree.setAlternatingRowColors(True)  # Alternating row colors for better readability
        self.server_tree.setRootIsDecorated(True)  # Show expand/collapse indicators
        self.server_tree.setIndentation(15)  # Indentation for child items
        self.server_tree.setAnimated(True)  # Animate expand/collapse
        
        # Improved selection behavior
        self.server_tree.setSelectionBehavior(QAbstractItemView.SelectRows)  # Select entire rows
        
        set_table_look(self.server_tree, f"""
            QTreeWidget {{
                background-color: #ffffff;
                alternate-background-color: #f5f7fa;
                font-size: 13px;
                outline: none;
                color: {_ServerTree.TEXT};
            }}
            QTreeWidget::item {{
                padding: 0px 8px;
                border: none;
                color: {_ServerTree.TEXT};
            }}
            QTreeWidget::item:selected {{
                background-color: {_ServerTree.SELECTED};
                color: #ffffff;
            }}
            QTreeWidget::item:hover:!selected {{
                background-color: #eef2f7;
            }}
        """)

        # Add tree with spacing
        layout.addWidget(self.server_tree, 1)  # Stretch factor for tree to take available space

        self.server_tree.setItemDelegateForColumn(1, _AddressDelegate(self.server_tree))
        self.server_tree.expanded.connect(self._fit_server_tree_columns)
        # Address column needs a healthy minimum so the header isn't clipped at narrow splitter widths
        header.setMinimumSectionSize(60)

        # Connect to unified update for stream + device tables
        # Use debounced handler to prevent rapid-fire updates on interface clicks
        self._selection_update_timer = QTimer()
        self._selection_update_timer.setSingleShot(True)
        self._selection_update_timer.timeout.connect(self._on_server_selection_changed_combined)
        self.server_tree.itemSelectionChanged.connect(self._debounced_selection_changed)

        # Right-click: a port goes online or offline or gets another MTU, a
        # server opens its console. Nothing on empty space.
        self.server_tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.server_tree.customContextMenuRequested.connect(
            self._on_server_tree_context_menu,
        )

        # --- Action Buttons Section (grouped separately, aligned with Streams pattern) ---
        # Wrap the action row in a styled QFrame so it has a subtle grey
        # "footer" background distinguishing it from the tree above —
        # matches the streams section's action bar styling exactly so
        # both sides of the top split look like siblings.
        tgen_action_bar = QFrame()
        tgen_action_bar.setStyleSheet(
            "QFrame { background-color: #f3f4f6; "
            "border-top: 1px solid #e5e7eb; border-radius: 0; }"
        )
        action_button_layout = QHBoxLayout(tgen_action_bar)
        action_button_layout.setAlignment(Qt.AlignLeft)
        # Unified with streams action bar: spacing=6, margins=(6,4,6,4)
        # inside the bordered footer.
        action_button_layout.setSpacing(6)
        action_button_layout.setContentsMargins(6, 4, 6, 4)

        # TGEN action buttons — identical to BTN_BASE in stream_control.py
        # (including the :disabled rule that was missing before, so a
        # disabled TGEN button now looks the same as a disabled streams
        # action button instead of staying at the resting style).
        TGEN_BTN_STYLE = (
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
        # Was 34×30 with 18px icons — pulled down to 28×24 with 14px
        # icons so the row's overall vertical footprint matches the
        # streams action bar's new compact size and the section feels
        # less chrome-heavy under the tree.
        TGEN_BTN_W, TGEN_BTN_H, TGEN_ICON = 28, 24, 14

        def _tgen_btn(icon_name, tooltip, slot, fallback_icon=None):
            btn = QPushButton()
            ipath = r_icon(f"icons/{icon_name}")
            if ipath:
                btn.setIcon(QIcon(ipath))
            elif fallback_icon:
                fpath = r_icon(f"icons/{fallback_icon}")
                if fpath:
                    btn.setIcon(QIcon(fpath))
            btn.setIconSize(QSize(TGEN_ICON, TGEN_ICON))
            btn.setFixedSize(TGEN_BTN_W, TGEN_BTN_H)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setToolTip(tooltip)
            btn.setStyleSheet(TGEN_BTN_STYLE)
            btn.clicked.connect(slot)
            return btn

        readd_port_button = _tgen_btn("readd.png", "Add Ports", self.readd_ports_dialog)
        action_button_layout.addWidget(readd_port_button)

        remove_interface_button = _tgen_btn("Trash.png", "Delete Port", self.remove_selected_interface)
        action_button_layout.addWidget(remove_interface_button)

        self.reset_interface_button = _tgen_btn(
            "reset_btn.png", "Reset Interface",
            self.reset_selected_interface,
            fallback_icon="reset.png",
        )
        action_button_layout.addWidget(self.reset_interface_button)

        refresh_interface_button = _tgen_btn(
            "refresh.png", "Refresh Interface List",
            self.refresh_selected_server_interfaces,
        )
        action_button_layout.addWidget(refresh_interface_button)

        self.server_console_button = _tgen_btn(
            "console.png", server_console.TITLE, self.open_server_console)
        action_button_layout.addWidget(self.server_console_button)

        # Stretch to align left (buttons stay on left, space on right)
        action_button_layout.addStretch(1)
        layout.addWidget(tgen_action_bar)

        # Finalize section. server_group is now the inner content widget
        # owned by self.server_tab_widget — set the layout on it and add
        # the tab widget (not the bare content) to the top splitter.
        self.server_group.setLayout(layout)
        self.top_section.addWidget(self.server_tab_widget)

        # Populate server tree with current servers and ports
        self.update_server_tree()

    def _fit_server_tree_columns(self, *_):
        """Whole names and the "Select" boxes; the address gets the rest."""
        for column, most in ((0, 180), (2, 100)):
            self.server_tree.resizeColumnToContents(column)
            if self.server_tree.columnWidth(column) > most:
                self.server_tree.setColumnWidth(column, most)

    def _filter_ports(self, *_):
        """Show what the filter above the tree asks for: the ports with this
        text, and whole servers. What is hidden is not selected any more,
        because Add Stream, Start and others go by the selection."""
        text = self._port_filter_input.text().strip().lower()
        if not text and self._open_before_filter is None:
            return
        tree, selection = self.server_tree, self.server_tree.selectionModel()
        servers = [(server, [server.child(i) for i in range(server.childCount())])
                   for server in map(tree.topLevelItem, range(tree.topLevelItemCount()))]
        if self._open_before_filter is None:
            self._open_before_filter = {
                server.text(1) for server, _ in servers if server.isExpanded()}
        # A server that was asked for its ports stays until they are there.
        asked = {one["address"] for one in self.server_interfaces
                 if one.get("online", True) and one.get("interfaces") is None}
        shown, hidden, found = [], [], []
        for server, ports in servers:
            name = server.data(0, Qt.UserRole).lower()
            whole = text in name or text in server.text(1).split("://")[-1].lower()
            fits = [whole or text in f"{name} - {port.text(0).lower()}" for port in ports]
            for port, fit in zip(ports, fits):
                (shown if fit else hidden).append(port)
            (shown if whole or any(fits) or server.text(1) in asked else hidden).append(server)
            if any(fits):
                found.append(server)
        for item in map(tree.itemFromIndex, selection.selectedRows()):
            if item in hidden:
                item.setSelected(False)
        if tree.currentItem() in hidden:    # else the next rebuild selects it
            selection.setCurrentIndex(QModelIndex(), QItemSelectionModel.NoUpdate)
        for item in hidden:
            item.setHidden(True)
        for item in shown:
            item.setHidden(False)
        for server in found if text else []:
            server.setExpanded(True)
        if not text:        # as before, but what is selected can be seen
            for server, ports in servers:
                server.setExpanded(server.text(1) in self._open_before_filter
                                   or any(port.isSelected() for port in ports))
            self._open_before_filter = None
            for item in tree.selectedItems()[:1]:
                tree.scrollToItem(item)

    def _show_selected(self):
        """A dialog has selected a port or a server that the filter hides:
        show everything again."""
        tree = self.server_tree
        for index in tree.selectionModel().selectedRows():  # selectedItems() leaves them out
            item = tree.itemFromIndex(index)
            if item.isHidden() or (item.parent() and item.parent().isHidden()):
                self._port_filter_input.clear()
                return

    def _debounced_selection_changed(self):
        """Debounced wrapper for selection change handler to prevent rapid-fire updates."""
        self._show_selected()
        # OPTIMIZATION: Use 0ms delay for instant feedback - QTimer.singleShot(0) defers to next event loop cycle
        # This allows the UI to respond immediately while still preventing excessive updates during rapid clicks
        self._selection_update_timer.stop()
        self._selection_update_timer.start(0)  # 0ms = next event loop cycle - instant but non-blocking
    
    def open_server_console(self):
        """The console of the server that is selected on the left, also by one
        of its ports, in the browser. Several servers: one page for each."""
        servers = self._get_selected_servers()
        if not servers:
            self._one_selected_server(server_console.TITLE)     # says what to do
        for server in servers:
            if not server_console.open_console(self, server["address"]):
                break

    def _on_server_tree_context_menu(self, pos):
        """v0.5.4: right-click context menu on server-tree
        interface items. Provides Set Online / Set Offline so the
        operator can bring an interface up or down via
        POST /api/interfaces/<name>/admin — no SSH needed.

        On a server it has the console of that server."""
        item = self.server_tree.itemAt(pos)
        if item is None:
            return
        parent = item.parent()
        if parent is None:
            address = item.text(1)
            menu = QMenu(self.server_tree)
            menu.addAction(server_console.menu_icon(menu), server_console.TITLE,
                           lambda: server_console.open_console(self, address))
            menu.exec_(self.server_tree.viewport().mapToGlobal(pos))
            return
        # Extract interface name. The display label is "Port:
        # <name>" or just "<name>" depending on the format the
        # tree was populated with — strip the prefix robustly.
        raw_label = (item.text(0) or "").strip()
        iface_name = raw_label
        for prefix in ("Port: ", "Port:", "🔵 ", "🟢 ", "🔴 ", "⚪ "):
            if iface_name.startswith(prefix):
                iface_name = iface_name[len(prefix):].strip()
                break
        if not iface_name:
            return
        # Resolve the server URL from the parent item. text(1) is
        # the address column in the tree headers.
        server_addr = (parent.text(1) or "").strip()
        if not server_addr:
            return

        # v0.5.5: clean menu labels — just "Online" / "Offline".
        # Operator already sees the interface name in the row
        # they right-clicked on; repeating it in the menu item
        # ("Set enp181s0f0np0 Online") is noisy. The tooltip
        # still echoes the full target so the operator can
        # confirm before clicking.
        menu = QMenu(self.server_tree)
        up_action = QAction("Online", menu)
        up_action.setToolTip(
            f"ip link set {iface_name} up via "
            f"POST /api/interfaces/{iface_name}/admin"
        )
        up_action.triggered.connect(
            lambda: self._set_interface_admin_state(server_addr, iface_name, "up"),
        )
        down_action = QAction("Offline", menu)
        down_action.setToolTip(
            f"ip link set {iface_name} down — STOPS any streams "
            f"using this interface."
        )
        down_action.triggered.connect(
            lambda: self._set_interface_admin_state(server_addr, iface_name, "down"),
        )
        mtu_action = QAction(port_mtu.menu_text(self, server_addr, iface_name), menu)
        mtu_action.setToolTip("The largest packet that this port sends. 9000 for jumbo frames.")
        mtu_action.triggered.connect(lambda: port_mtu.change(self, server_addr, iface_name))
        if item.text(1) == "DPDK":
            for action in (up_action, down_action, mtu_action):
                action.setEnabled(False)
                action.setToolTip("DPDK has this card. Unbind it first.")
        menu.setToolTipsVisible(True)
        menu.addAction(up_action)
        menu.addAction(down_action)
        menu.addSeparator()
        menu.addAction(mtu_action)
        menu.exec_(self.server_tree.viewport().mapToGlobal(pos))

    def _update_iface_icon_for_operstate(self, server_addr, iface, operstate):
        """v0.5.43: walk the server tree, find the port_item whose
        parent matches `server_addr` and whose label matches `iface`,
        and update its icon based on `operstate` from /sys/class/net.

        operstate values:
          "up"      — kernel says link is up → green dot
          "down"    — kernel says down → red dot
          "unknown" — virtual / loopback / driver doesn't report.
                      Treat as "up" since the admin state IS up
                      (operator just set it).

        Falls through quietly if the tree structure doesn't match
        the expected layout — the staggered update_server_tree()
        calls scheduled after this serve as backup.
        """
        if not hasattr(self, "server_tree"):
            return
        # The port label may have had a "Port: ", emoji prefix, or
        # both stripped earlier — match on suffix.
        ops = (operstate or "").strip().lower()
        if ops in ("up", "unknown"):
            icon = QIcon(r_icon("icons/green_dot.png"))
            tooltip_state = "Up"
        elif ops == "down":
            icon = QIcon(r_icon("icons/red_dot.png"))
            tooltip_state = "Down"
        else:
            return
        scaled = QIcon(icon.pixmap(12, 12))
        root = self.server_tree.invisibleRootItem()
        for i in range(root.childCount()):
            srv_item = root.child(i)
            # v0.5.421 (audit stream-II1): match on column 1 (the
            # Server Address column) not column 0. The TG server
            # row's col 0 is populated by setItemWidget with a
            # composite "status LED + TG N" widget, so text(0) is
            # ALWAYS the empty string that QTreeWidgetItem was
            # constructed with at line ~1647. Pre-fix this loop
            # read col 0, found "", `server_addr not in ""` was
            # True → every server row was skipped → no iface
            # icon ever got updated via the admin-command fast
            # path (operator saw chip stuck on last-known
            # state until the next full /api/interfaces refresh
            # which v0.5.421 II2 ALSO had to force).
            srv_label = (srv_item.text(1) or "").lower()
            if srv_label != server_addr.lower():
                continue  # another server can have a port of the same name
            for j in range(srv_item.childCount()):
                child = srv_item.child(j)
                child_label = child.text(0) or ""
                # Strip known prefixes the way line ~375 does.
                stripped = child_label
                for prefix in ("Port: ", "Port:", "🔵 ", "🟢 ",
                               "🔴 ", "⚪ "):
                    if stripped.startswith(prefix):
                        stripped = stripped[len(prefix):]
                if stripped.strip() == iface or stripped.endswith(iface):
                    child.setIcon(0, scaled)
                    child.setToolTip(0, f"{iface} - {tooltip_state}")
                    return

    def _set_interface_admin_state(self, server_addr, iface, state):
        """v0.5.4: POST to /api/interfaces/<iface>/admin and surface
        the result in a small QMessageBox. Confirmation for
        state=down is intentionally required (it stops streams);
        state=up has no confirmation (it's idempotent and safe)."""
        try:
            from PyQt5.QtWidgets import QMessageBox
        except Exception:
            return
        # Down is destructive (stops streams on this iface). Up is
        # safe / idempotent.
        if state == "down":
            ret = QMessageBox.warning(
                self, "Set Interface Offline",
                f"⚠ Set {iface} on {server_addr} OFFLINE?\n\n"
                f"All streams using this interface will stop.",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if ret != QMessageBox.Yes:
                return
        # v0.5.426 (audit stream-NN5): run the admin POST on a
        # background QThread. Pre-fix the sync `_requests.post(url,
        # json=..., timeout=5)` on the UI thread froze the client
        # for up to 5s on every right-click → Online/Offline against
        # an unreachable server. Mirror the KK1 shape (traffic_client/
        # main.py `clear_all_devices_on_server`) — worker emits a
        # `done(ok, status, body_json_or_None, err_msg)` signal, slot
        # runs on the main thread and preserves the full post-200
        # chain (icon paint, v0.5.422 JJ1 cache mutation, JJ2 three
        # staggered single-iface refetches).
        try:
            import requests as _requests
            from PyQt5.QtCore import QThread, pyqtSignal
            base = server_addr.rstrip("/")
            if "://" not in base:
                base = f"http://{base}"
            url = f"{base}/api/interfaces/{iface}/admin"

            class _AdminStateWorker(QThread):
                # (ok, status_code, body_dict_or_text, err_msg)
                done = pyqtSignal(bool, int, object, str)

                def __init__(self, u, st):
                    super().__init__()
                    self._u = u
                    self._st = st

                def run(self):
                    try:
                        _r = _requests.post(self._u, json={"state": self._st}, timeout=5)
                    except Exception as _ex:
                        self.done.emit(False, 0, None, str(_ex))
                        return
                    try:
                        _body = _r.json() if _r.headers.get("content-type", "").startswith("application/json") else _r.text[:400]
                    except Exception:
                        _body = _r.text[:400] if _r.text else ""
                    self.done.emit(_r.status_code == 200, _r.status_code, _body, "")

            _worker = _AdminStateWorker(url, state)

            def _on_done(ok_flag, status_code, body, err_msg):
                # `server_addr`, `iface`, `state` are captured from
                # the enclosing method via closure — no default-arg
                # rebinding (the slot fires once per worker.done,
                # which outlives this method only via the keepalive
                # ref so the closure capture is safe).
                if err_msg:
                    QMessageBox.warning(
                        self, "Interface admin failed",
                        f"Could not reach {server_addr}: {err_msg}",
                    )
                    return
                if status_code == 404:
                    QMessageBox.warning(
                        self, "Interface admin not supported",
                        f"{server_addr} runs an older netgen that can't switch a "
                        f"port on or off. Upgrade it to use Set Online / Offline.",
                    )
                    return
                if not ok_flag:
                    QMessageBox.warning(
                        self, "Interface admin failed",
                        f"{iface} on {server_addr} was not set {'online' if state == 'up' else 'offline'}.\n\n"
                        f"{body_reason(body, status_code)}",
                    )
                    return
                body_dict = body if isinstance(body, dict) else {}
                operstate = body_dict.get("operstate", "unknown")
                QMessageBox.information(
                    self, "Interface state",
                    f"✓ {iface} on {server_addr}:\n\n"
                    f"  requested: {state}\n"
                    f"  kernel says: {operstate}",
                )
                # v0.5.43 icon paint + v0.5.422 JJ1 cache mutation +
                # v0.5.422 JJ2 three staggered single-iface refetches.
                # All three post-200 side effects now run inside the
                # slot (v0.5.426 NN5), so an unreachable server can't
                # freeze the operator for 5s during the POST.
                try:
                    self._update_iface_icon_for_operstate(
                        server_addr, iface, operstate,
                    )
                except Exception as _e:
                    logger.debug(f"[INTERFACE ADMIN] icon update failed: {_e}")
                # v0.5.422 (audit stream-JJ1 — follow-up to II1 + II2):
                # mutate the cached iface entry in-place so a later
                # full `update_server_tree` renders the correct state
                # WITHOUT invalidating the whole cache (and the
                # visible tree collapse/expand the pre-JJ1 shape
                # caused).
                try:
                    for _srv in getattr(self, "server_interfaces", []):
                        if _srv.get("address", "") != server_addr:
                            continue
                        _cached = _srv.get("interfaces") or []
                        for _ent in _cached:
                            if _ent.get("name") == iface:
                                _ent["status"] = operstate if operstate in ("up", "down") else _ent.get("status")
                                _ent["operstate"] = operstate
                                break
                        break
                except Exception as _mut_exc:
                    logger.debug(f"[INTERFACE ADMIN] cache mutate failed: {_mut_exc}")
                # v0.5.422 (audit stream-JJ2): three staggered
                # single-iface refetches (500ms / 3s / 8s) catch
                # slow Mellanox 100G/200G carrier negotiation
                # without rebuilding the whole tree. Each refetch
                # now ALSO uses a QThread (v0.5.426 NN5 — the pre-
                # NN5 closure ran `requests.get` synchronously on
                # the UI thread via QTimer.singleShot — on an
                # unreachable server that was a 3s UI stall three
                # times per Online/Offline click).
                def _refresh_this_iface_only(_srv_addr=server_addr, _iface=iface):
                    try:
                        from PyQt5.QtCore import QThread as _QT, pyqtSignal as _ps
                        import requests as _r2

                        class _IfaceRefetchWorker(_QT):
                            got = _ps(object)  # json or None

                            def __init__(self, u):
                                super().__init__()
                                self._u = u

                            def run(self):
                                try:
                                    _rp = _r2.get(self._u, timeout=3)
                                    if _rp.status_code == 200:
                                        self.got.emit(_rp.json())
                                        return
                                except Exception:
                                    pass
                                self.got.emit(None)

                        _base = _srv_addr.rstrip("/")
                        if "://" not in _base:
                            _base = f"http://{_base}"
                        _rw = _IfaceRefetchWorker(f"{_base}/api/interfaces")

                        def _on_got(_data, _sa=_srv_addr, _ii=_iface):
                            if _data is None:
                                return
                            _list = _data if isinstance(_data, list) else _data.get("interfaces", [])
                            for _ent in _list:
                                if _ent.get("name") == _ii:
                                    _new_ops = _ent.get("operstate") or _ent.get("status") or ""
                                    for _srv in getattr(self, "server_interfaces", []):
                                        if _srv.get("address", "") != _sa:
                                            continue
                                        for _c in (_srv.get("interfaces") or []):
                                            if _c.get("name") == _ii:
                                                _c["status"] = _ent.get("status", _c.get("status"))
                                                _c["operstate"] = _new_ops
                                                break
                                        break
                                    try:
                                        self._update_iface_icon_for_operstate(_sa, _ii, _new_ops)
                                    except Exception:
                                        pass
                                    return

                        _rw.got.connect(_on_got)
                        try:
                            from utils.qthread_keepalive import keep as _keep
                            _keep(_rw)
                        except Exception:
                            pass
                        _rw.start()
                    except Exception as _ex:
                        logger.debug(
                            f"[INTERFACE ADMIN] JJ2 iface-only refresh failed: {_ex}"
                        )
                QTimer.singleShot(500, _refresh_this_iface_only)
                QTimer.singleShot(3000, _refresh_this_iface_only)
                QTimer.singleShot(8000, _refresh_this_iface_only)

            _worker.done.connect(_on_done)
            try:
                from utils.qthread_keepalive import keep
                keep(_worker)
            except Exception:
                pass
            _worker.start()
        except Exception as exc:
            QMessageBox.warning(
                self, "Interface admin failed",
                f"Could not set up admin-state worker for {server_addr}: {exc}",
            )

    def _on_server_selection_changed_combined(self):
        """Update both stream and device tables on server tree selection change."""
        # Update main window server URL based on selection
        self._update_main_window_server_url()

        # v0.4.7: kick the DPDK readiness chip the moment the operator
        # switches TGs. Pre-v0.4.7 the chip kept showing the previous
        # TG's state until its own 30-sec poll fired — operators saw
        # "green" for a known-bad server because the chip hadn't
        # caught up yet. refresh() is now async (QThread-backed) so
        # this call returns immediately; the UI doesn't block.
        try:
            chip = getattr(self, "dpdk_chip", None)
            if chip is not None and hasattr(chip, "refresh"):
                chip.refresh()
        except Exception:
            pass  # never break selection on a chip glitch

        self._refresh_one_server_tabs()

        # OPTIMIZATION: Update device table immediately for instant feedback
        if hasattr(self, "devices_tab") and hasattr(self, "all_devices"):
            self.devices_tab.update_device_table(self.all_devices)

            # OPTIMIZATION: Defer protocol table updates to run after device table is displayed
            # This makes the device table appear instantly while protocol tables update in background
            QTimer.singleShot(0, lambda: self._update_protocol_tables())

        # OPTIMIZATION: Defer stream table update to avoid blocking
        QTimer.singleShot(0, lambda: self._update_stream_table_if_exists())

        # Update statistics when selection changes (to show stats for selected TG)
        if hasattr(self, "fetch_and_update_statistics"):
            QTimer.singleShot(50, lambda: self.fetch_and_update_statistics())
    
    def _refresh_one_server_tabs(self):
        """Another server may be the chosen one now: the tabs that show one
        server follow at once, not at their next refresh."""
        for name in ("topology_tab", "l2_emulation_tab", "stateful_tcp_tab"):
            tab = getattr(self, name, None)
            if tab is not None and tab.isVisible():
                tab.refresh()

    def _update_protocol_tables(self):
        """Update protocol tables in background after device table is shown."""
        if not hasattr(self, "devices_tab"):
            return
        
        # Update protocol tables to show only devices from selected TGen ports
        if hasattr(self.devices_tab, "update_bgp_table"):
            self.devices_tab.update_bgp_table()
        if hasattr(self.devices_tab, "update_ospf_table"):
            self.devices_tab.update_ospf_table()
        if hasattr(self.devices_tab, "update_isis_table"):
            self.devices_tab.update_isis_table()
        # Update VXLAN table to show only devices from selected TGen ports
        if hasattr(self.devices_tab, "vxlan_handler") and hasattr(self.devices_tab.vxlan_handler, "refresh_vxlan_table"):
            self.devices_tab.vxlan_handler.refresh_vxlan_table()
        # The DHCP table kept the rows of the server that was selected before.
        dhcp_table = getattr(self.devices_tab, "dhcp_table", None)
        if dhcp_table is not None and dhcp_table.isVisible():
            self.devices_tab.dhcp_handler.refresh_dhcp_status()
    
    def _update_stream_table_if_exists(self):
        """Update stream table if the method exists."""
        if hasattr(self, "update_stream_table"):
            self.update_stream_table()

    def _update_main_window_server_url(self):
        """Update main window server URL based on current server tree selection."""
        try:
            selected_items = self.server_tree.selectedItems()
            if selected_items:
                selected_item = selected_items[0]
                server_item = selected_item.parent() if selected_item.parent() else selected_item
                server_address = server_item.text(1)
                if server_address.startswith(("http://", "https://")):
                    # Update the main window's server URL
                    self.server_url = server_address
                    # print(f"[DEBUG SERVER] Updated main_window.server_url to: {self.server_url}")
                else:
                    pass  # Invalid server address format
            else:
                pass  # No server selected in tree
        except Exception:
            pass  # Error updating server URL

    def sync_ui_to_stream_model(self):
        """Force sync of stream table UI values (ComboBoxes) back into self.streams model."""
        for row in range(self.stream_table.rowCount()):
            port_item = self.stream_table.item(row, 1)
            name_item = self.stream_table.item(row, 2)
            if not port_item or not name_item:
                continue

            port_text = port_item.text().strip()
            name = name_item.text().strip()

            port_key = self._port_key_of_row(name_item, port_text)
            if not port_key:
                continue
            
            stream_list = self.streams.get(port_key, [])

            for stream in stream_list:
                if not isinstance(stream, dict):
                    continue
                ps = stream.setdefault("protocol_selection", {})
                stream_name = ps.get("name") or stream.get("name", "")
                if stream_name == name:
                    # Enabled checkbox (was a Yes/No combo in older revisions)
                    enabled_widget = self.stream_table.cellWidget(row, 3)
                    if enabled_widget is not None:
                        is_enabled = _read_enabled_cell(enabled_widget)
                        ps["enabled"] = is_enabled
                        stream["enabled"] = is_enabled

                    # Flow Tracking ComboBox
                    flow_widget = self.stream_table.cellWidget(row, 15)
                    if flow_widget and flow_widget.isEnabled():
                        is_flow = flow_widget.currentText().lower() == "yes"
                        ps["flow_tracking_enabled"] = is_flow
                        stream["flow_tracking_enabled"] = is_flow
                    
                    # Frame Size (column 8) - sync from table to model
                    frame_size_item = self.stream_table.item(row, 8)
                    if frame_size_item:
                        frame_size_text = frame_size_item.text().strip()
                        if frame_size_text:
                            try:
                                frame_size_int = int(frame_size_text)
                                if 64 <= frame_size_int <= 9216:
                                    frame_size_str = str(frame_size_int)
                                    ps["frame_size"] = frame_size_str
                                    stream["frame_size"] = frame_size_str
                            except (ValueError, TypeError):
                                pass  # Skip invalid values
                    
                    break  # Found the stream, no need to continue



    def update_stream_table(self):
        """Update the stream table with streams for all selected TG ports."""
        from PyQt5.QtCore import QSignalBlocker, QTimer
        from functools import partial
        import time

        # Debounce rapid updates - only update if enough time has passed since last update
        current_time = time.time()
        if hasattr(self, "_last_stream_table_update") and (current_time - self._last_stream_table_update) < 0.5:
            # Schedule a delayed update instead of skipping
            if hasattr(self, "_stream_table_update_timer"):
                self._stream_table_update_timer.stop()
            self._stream_table_update_timer = QTimer()
            self._stream_table_update_timer.setSingleShot(True)
            self._stream_table_update_timer.timeout.connect(self._do_update_stream_table)
            self._stream_table_update_timer.start(500)  # 500ms delay
            return
        
        self._do_update_stream_table()

    def _selected_port_names(self):
        """The ports that are selected in the server tree, as "TG n - port"."""
        selected_ports = []
        if getattr(self, "server_tree", None):
            for item in self.server_tree.selectedItems():
                parent = item.parent()
                if parent:
                    # Extract TG ID from the custom widget in column 0
                    tg_id_widget = self.server_tree.itemWidget(parent, 0)
                    tg_id = None
                    if tg_id_widget:
                        tg_id_label = tg_id_widget.findChild(QLabel)
                        if tg_id_label:
                            tg_id = tg_id_label.text()

                    # Fallback: get from server_interfaces based on parent item index
                    if not tg_id:
                        parent_index = self.server_tree.indexOfTopLevelItem(parent)
                        if parent_index >= 0 and parent_index < len(self.server_interfaces):
                            server = self.server_interfaces[parent_index]
                            tg_id = f"TG {server.get('tg_id', '0')}"

                    if not tg_id:
                        continue  # Skip if we can't determine TG ID

                    port_name = item.text(0).strip()  # Interface name (no bullet prefix since we use icons)
                    selected_ports.append(f"{tg_id} - {port_name}")
        return selected_ports

    def _offline_tg_ids(self):
        """The servers that don't answer, as {"TG n"}."""
        return {f"TG {server['tg_id']}" for server in getattr(self, "server_interfaces", [])
                if not server.get("online", True)}

    def _do_update_stream_table(self):
        """Internal method to actually update the stream table."""
        from PyQt5.QtCore import QSignalBlocker
        from functools import partial
        import time
        
        # Import here to avoid repeated imports in lambda/partial calls
        # (already imported above, but keeping for clarity)

        # Guard against re-entrancy while we repopulate
        if not hasattr(self, "_populating_table"):
            self._populating_table = False
        if self._populating_table:
            # print(f"[STREAM TABLE] Skipping update - already populating (flag is True)")
            return  # Already updating, skip this call
        
        # Defer the refresh ONLY for in-progress input a rebuild would
        # destroy — an open inline editor or an open combo dropdown.
        #
        # We deliberately do NOT defer on mere selection or table focus.
        # Selection is saved + restored across every rebuild (see
        # selected_stream_ids below), so a refresh can't lose it; and an
        # explicit user action that changes the model then refreshes —
        # most importantly Delete (remove_selected_stream) — happens while
        # the affected row is still selected. Deferring on has_selection
        # made the deleted row never disappear ("delete not working"), so
        # selection/focus are intentionally excluded from the guard.

        # Is an inline cell editor open in the stream table? Shared helper
        # checks both the view's EditingState and whether a genuine editor
        # child holds focus (state() alone is unreliable on PyQt5 5.15.11 +
        # Python 3.14). It deliberately ignores mere table/viewport focus
        # and selection, so this guard defers ONLY for real in-progress
        # edits — not for clicking a row (which broke delete in 0.2.50/51).
        editor_open = False
        try:
            from utils.qt_table_guard import table_has_open_editor
            editor_open = table_has_open_editor(self.stream_table)
        except Exception:
            pass

        # Check if any combo box dropdown is open (columns 3 and 15)
        combo_dropdown_open = False
        try:
            for row in range(self.stream_table.rowCount()):
                # Enabled column (3) is now a checkbox — nothing to "open", so no check needed.
                # Flow Tracking (15) is still a combo and can have an open dropdown we must
                # not refresh through.
                flow_combo = self.stream_table.cellWidget(row, 15)
                if flow_combo and isinstance(flow_combo, QComboBox):
                    if flow_combo.view().isVisible():
                        combo_dropdown_open = True
                        break
        except (AttributeError, RuntimeError, TypeError):
            # If we can't check, assume no dropdown is open
            pass
        
        if editor_open or combo_dropdown_open:
            # Defer the refresh while the user has an inline editor or a
            # combo dropdown open. Schedule a single catch-up retry so the
            # deferred refresh isn't lost, then ALWAYS skip the rebuild this
            # pass.
            #
            # BUGFIX (edit): the `return` used to be nested under
            # `if not self._pending_stream_refresh`, so only the *first*
            # poll during an edit was deferred. The 2nd+ poll (the stats
            # poller fires every ~2s, an edit takes longer) found the flag
            # already True, fell through, and rebuilt the table mid-edit —
            # closing the editor. Returning unconditionally keeps the editor
            # open for the whole edit; the periodic poll refreshes once the
            # user is done (which clears _pending_stream_refresh below).
            delay_ms = 1000 if combo_dropdown_open else 500
            if not getattr(self, "_pending_stream_refresh", False):
                self._pending_stream_refresh = True
                QTimer.singleShot(delay_ms, lambda: self._do_update_stream_table())
            return

        # print(f"[STREAM TABLE] Starting _do_update_stream_table() - _populating_table was False")
        self._populating_table = True
        self._pending_stream_refresh = False  # Clear pending flag
        # Block signals temporarily to prevent itemChanged from firing during population
        # This prevents handle_inline_edit from being called during table refresh
        self.stream_table.blockSignals(True)
        self._last_stream_table_update = time.time()
        # print(f"[STREAM TABLE] Set _populating_table to True, starting table update...")

        # Save current selection before clearing table
        selected_stream_ids = set()
        selected_rows = self.stream_table.selectionModel().selectedRows() if hasattr(self.stream_table, 'selectionModel') else []
        for index in selected_rows:
            name_item = self.stream_table.item(index.row(), 2)  # Name column has stream_id in UserRole
            if name_item:
                stream_id = name_item.data(Qt.UserRole)
                if stream_id:
                    selected_stream_ids.add(stream_id)

        # Counters for the action-bar status chip. Initialised before the
        # try so the finally block can read them even if we bail early.
        row_count = 0
        running_count = 0

        try:
            self.stream_table.setRowCount(0)

            # v0.3.11: the per-row `search_box` filter was removed —
            # the top-of-tab `_stream_filter_input` (parity with
            # Devices / L2 Emulation / Stateful TCP) now owns
            # filtering, applied in-place via `setRowHidden` from the
            # `finally` block below. Keep `search_term` as the empty
            # string so the row-skip branch downstream is a no-op
            # without touching its conditional structure.
            search_term = ""

            self.stream_table.setColumnCount(17)
            self.stream_table.setHorizontalHeaderLabels([
                "Status", "Interface", "Name", "Enabled", "Details", "Frame Type",
                "Min Size", "Max Size", "Fixed Size", "Rate", "VLAN", "L2", "L3", "L4", "RX Port", "Flow Tracking",
                "Duration"
            ])

            # Step 1: Get selected ports (if any)
            selected_ports = self._selected_port_names()

            # Step 2: The servers of the session. A server that is away for a
            # moment keeps its streams in the table, with a gray dot.
            servers = {f"TG {server['tg_id']}": server
                       for server in getattr(self, "server_interfaces", [])}
            offline_tg_ids = self._offline_tg_ids()
            
            # print(f"[DEBUG STREAM TABLE] Selected ports: {selected_ports}")
            # print(f"[DEBUG STREAM TABLE] Available streams: {list(getattr(self, 'streams', {}).keys())}")

            row_count = 0
            running_count = 0

            # v0.5.406 (audit stats-Y1): the structural rebuild
            # below reads stream["status"] directly to pick the
            # dot color. That bypasses the W1/W4 pin (v0.5.405)
            # in exactly the case that motivated the pin — user
            # clicks Stop, server races back with status="running"
            # for one poll, poll writes stream["status"]="running"
            # (via _paint_green before we can pin), then any
            # structural rebuild (add/remove/edit stream, port
            # selection change, server data refresh, sort) picks
            # up "running" and paints green. Read the pin dict
            # once, hoisted out of the port loop; the per-stream
            # branch below forces red inside the grace window.
            _pinned_rebuild = getattr(self, "_client_stopped_streams", None) or {}
            # v0.5.410 (audit stream-AA1): pin is now indefinite;
            # cleared explicitly by start or by server-confirmed
            # stopped (see AA2 in statistics_section.py).
            _GRACE_S_REBUILD = float("inf")
            import time as _time_rebuild
            _now_rebuild = _time_rebuild.monotonic()

            # All rows at once: with rows added one by one, Qt lays out the
            # whole table again for each checkbox that is put into it.
            self.fit_stream_columns(False)
            self.stream_table.setRowCount(
                sum(len(some) for some in getattr(self, "streams", {}).values()))

            # Step 3: Build table from model
            for port, streams in getattr(self, "streams", {}).items():
                tg_id = port.split(" - ")[0]
                if tg_id not in servers:
                    continue

                # Check if this port matches any selected port (handle both formats)
                # If no ports are selected, show the streams of all servers
                port_matches = True  # Default: show all if nothing selected
                if selected_ports:
                    port_matches = False  # Only filter if ports are selected
                    for selected_port in selected_ports:
                        # Normalize both formats for comparison
                        # Stream key format: "TG 0 - Port: ens5np0" or "TG 0 - ens5np0"
                        # Selected port format: "TG 0 - ens5np0" or "TG 0 - Port: ens5np0"
                        port_normalized = port.replace("Port: ", "").strip()
                        selected_port_normalized = selected_port.replace("Port: ", "").strip()
                        # Also try matching just the port name part
                        port_parts = port_normalized.split(" - ")
                        selected_parts = selected_port_normalized.split(" - ")
                        if len(port_parts) >= 2 and len(selected_parts) >= 2:
                            # Compare TG ID and port name separately
                            if port_parts[0].strip() == selected_parts[0].strip() and port_parts[-1].strip() == selected_parts[-1].strip():
                                port_matches = True
                                break
                        # Fallback: exact match after normalization
                        if port_normalized == selected_port_normalized:
                            port_matches = True
                            break
                    if not port_matches:
                        continue

                # Previously: tracked `_port_first_row_rendered` and replaced
                # the iface text with "↳" on every row after the first to
                # collapse a port with multiple streams into a visual group.
                # That decoration was confusing — users read the "↳" as the
                # actual iface name, and it created a parallel "bogus iface
                # name" universe that broke Edit, Remove, and the stats poll
                # in turn (each had to be taught about the marker). The
                # cumulative cost wasn't worth the small visual gain. Now
                # every row shows its real iface name; the table just has
                # the iface repeated when streams share a port. Sort + the
                # alternating row colors already give enough visual grouping.
                for stream in streams:
                    ps = stream.get("protocol_selection", {})

                    name_lower = (ps.get("name", "") or stream.get("name", "") or "").lower()
                    l4_lower = (ps.get("L4", "") or "").lower()

                    if search_term and (search_term not in port.lower()
                                        and search_term not in name_lower
                                        and search_term not in l4_lower):
                        continue

                    # (0) Status (read-only) — inline-painted circular dot
                    # via status_dot_icon() instead of the PNG sprite. The
                    # 256×256 sprite was rendering with visible aliasing
                    # at 12-14px and read as a square block on high-DPI
                    # Macs. Painting via QPainter gives a clean circle at
                    # every size. Tooltip + accessibility text still
                    # carry the status for colourblind users.
                    from utils.qicon_loader import status_dot_icon
                    status = stream.get("status", "stopped")
                    # v0.5.406 (audit stats-Y1): honor the client-stop
                    # pin here — otherwise a rebuild triggered right
                    # after a Stop click paints green because
                    # stream["status"] got flipped back to "running"
                    # by a racing stats poll (server hadn't seen the
                    # stop yet, _paint_green ran) before we could pin.
                    _sid_for_pin = stream.get("stream_id")
                    _pin_ts_r = _pinned_rebuild.get(_sid_for_pin) if _sid_for_pin else None
                    if tg_id in offline_tg_ids:
                        dot_color, status_label = "gray", "Server offline"
                    elif stream.get("stream_id") in (self.__dict__.get("_in_flight_stream_ids") or ()):
                        dot_color, status_label = "yellow", "Waiting for the server"
                    elif _pin_ts_r is not None and (_now_rebuild - _pin_ts_r) < _GRACE_S_REBUILD:
                        dot_color, status_label = "red", "Stopped"
                    elif status == "running":
                        running_count += 1
                        dot_color, status_label = "green", "Running"
                    elif status == "rx_tracking":
                        dot_color, status_label = "blue", "Tracking RX"
                    else:
                        dot_color, status_label = "red", "Stopped"
                    status_item = QTableWidgetItem()
                    status_item.setIcon(status_dot_icon(dot_color, 14))
                    status_item.setFlags(Qt.ItemIsEnabled)
                    status_item.setToolTip(status_label)
                    status_item.setData(Qt.AccessibleTextRole, status_label)
                    self.stream_table.setItem(row_count, 0, status_item)

                    # (1) Interface (read-only) — show the iface name on every
                    # row, with its server when there are several: two of them
                    # can have a port of the same name.
                    # The previous "↳" continuation marker for
                    # second-and-later streams sharing a port has been
                    # removed (see comment on the for-loop above).
                    interface_name = port.split(" - ")[-1] if " - " in port else port
                    if ":" in interface_name:
                        interface_name = interface_name.rsplit(":", 1)[-1].strip()
                    if "Port:" in interface_name:
                        interface_name = interface_name.replace("Port:", "").strip()
                    iface_item = QTableWidgetItem(
                        f"{tg_id} - {interface_name}" if len(servers) > 1 else interface_name)
                    iface_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    iface_item.setToolTip(
                        f"{tg_id} - {interface_name}  ({servers[tg_id].get('address', '')})")
                    self.stream_table.setItem(row_count, 1, iface_item)

                    # Ensure stream_id exists (belt & suspenders)
                    sid = stream.get("stream_id")
                    if not sid and hasattr(self, "_alloc_stream_id"):
                        sid = self._alloc_stream_id()
                        stream["stream_id"] = sid

                    # (2) Name (editable) + stash stream_id
                    name_val = ps.get("name", "") or stream.get("name", "") or ""
                    # Trace: compare against any current text in row 2 to detect
                    # populate-overwriting-an-edit. (Cheap; INFO-level.)
                    existing = self.stream_table.item(row_count, 2)
                    if existing is not None and existing.text().strip() != name_val:
                        logger.info(
                            f"[STREAM TABLE] row={row_count} name in cell={existing.text()!r} "
                            f"!= model={name_val!r} (stream_id={sid!r}) — populate will overwrite"
                        )
                    name_item = QTableWidgetItem(name_val)
                    name_item.setData(Qt.UserRole, sid)
                    name_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsEditable)
                    self.stream_table.setItem(row_count, 2, name_item)

                    # (3) Enabled via centred checkbox (lighter than the previous Yes/No combo)
                    enabled_raw = stream.get("enabled")
                    if enabled_raw is None:
                        enabled_raw = ps.get("enabled", False)
                    enabled_widget, enabled_checkbox = _make_enabled_cell(bool(enabled_raw))
                    enabled_checkbox.setEnabled(status != "rx_tracking")
                    enabled_checkbox.setToolTip("Include this stream when starting traffic")
                    # Use functools.partial to bind the row at connect time and avoid
                    # late-binding/segfault issues when the table is rebuilt mid-signal.
                    enabled_checkbox.stateChanged.connect(
                        partial(self.handle_enabled_combo_change, row=row_count)
                    )
                    self.stream_table.setCellWidget(row_count, 3, enabled_widget)

                    # (4–13) Protocol fields
                    column_keys = [
                        "details", "frame_type", "frame_min", "frame_max", "frame_size",
                        "rate", "VLAN", "L2", "L3", "L4"
                    ]
                    protocol_data = stream.get("protocol_data", {}) or {}
                    recorded = settings_of(stream)
                    
                    for offset, key in enumerate(column_keys):
                        # Read from protocol_selection first, fallback to top-level stream
                        value = ps.get(key) or stream.get(key, "")
                        col_index = 4 + offset
                        if key == "rate":
                            value = rate_of(stream)

                        # v0.2.78: SR-MPLS badge on the Details cell —
                        # operator can spot MPLS streams in the table
                        # without opening each editor. mpls_labels
                        # (list/str) is the SR-MPLS stack;
                        # mpls_label is the legacy single-label field.
                        if key == "details":
                            mpls_labels = (ps.get("mpls_labels")
                                           or stream.get("mpls_labels"))
                            n_labels = 0
                            if isinstance(mpls_labels, str):
                                n_labels = len([
                                    s for s in
                                    mpls_labels.replace(";", ",").split(",")
                                    if s.strip()
                                ])
                            elif isinstance(mpls_labels, (list, tuple)):
                                # Filter out None / "" / 0 explicitly;
                                # `str(None).strip()` is "None" (truthy),
                                # which would over-count a trailing None.
                                n_labels = len([
                                    x for x in mpls_labels
                                    if x not in (None, "", 0, "0")
                                    and str(x).strip()
                                ])
                            badge = ""
                            if n_labels > 1:
                                badge = f"  [MPLS ×{n_labels}]"
                            elif n_labels == 1:
                                badge = "  [MPLS]"
                            else:
                                legacy = (ps.get("mpls_label")
                                          or stream.get("mpls_label"))
                                if legacy not in (None, "", 0, "0"):
                                    badge = "  [MPLS]"
                            if badge:
                                value = f"{value or ''}{badge}".strip()

                        # Normalize frame_size in the model if invalid
                        if key == "frame_size":
                            # Validate frame_size: must be a number between 64 and 9216
                            try:
                                frame_size_int = int(str(value)) if value else 0
                                if frame_size_int < 64 or frame_size_int > 9216:
                                    value = "64"  # Invalid range, use default
                                else:
                                    value = str(frame_size_int)  # Normalize to string
                            except (ValueError, TypeError):
                                value = "64"  # Invalid value, use default
                            ps["frame_size"] = value
                            stream["frame_size"] = value
                        
                        # Normalize frame_type, frame_min, frame_max if missing
                        elif key == "frame_type":
                            if not value:
                                value = "Fixed"
                                ps["frame_type"] = value
                                stream["frame_type"] = value
                        elif key == "frame_min":
                            # Validate frame_min: must be a number between 64 and 9216, and <= frame_max
                            try:
                                frame_min_int = int(str(value)) if value else 0
                                frame_max_val = int(ps.get("frame_max") or stream.get("frame_max") or 1518)
                                
                                if frame_min_int < 64 or frame_min_int > 9216:
                                    value = "64"  # Invalid range, use default
                                elif frame_min_int > frame_max_val:
                                    # frame_min must be <= frame_max, adjust to frame_max if needed
                                    value = str(min(frame_max_val, 9216))  # Ensure at most 9216
                                else:
                                    value = str(frame_min_int)  # Normalize to string
                            except (ValueError, TypeError):
                                value = "64"  # Invalid value, use default
                            ps["frame_min"] = value
                            stream["frame_min"] = value
                        elif key == "frame_max":
                            # Validate frame_max: must be a number between 64 and 9216, and >= frame_min
                            try:
                                frame_max_int = int(str(value)) if value else 0
                                frame_min_val = int(ps.get("frame_min") or stream.get("frame_min") or 64)
                                
                                if frame_max_int < 64 or frame_max_int > 9216:
                                    value = "1518"  # Invalid range, use default
                                elif frame_max_int < frame_min_val:
                                    # frame_max must be >= frame_min, adjust to frame_min if needed
                                    value = str(max(frame_min_val, 64))  # Ensure at least 64
                                else:
                                    value = str(frame_max_int)  # Normalize to string
                            except (ValueError, TypeError):
                                value = "1518"  # Invalid value, use default
                            ps["frame_max"] = value
                            stream["frame_max"] = value
                            
                            # Re-validate frame_min after frame_max is set to ensure consistency
                            # This handles the case where frame_min was set before frame_max
                            frame_min_current = ps.get("frame_min") or stream.get("frame_min")
                            if frame_min_current:
                                try:
                                    frame_min_int = int(str(frame_min_current))
                                    frame_max_int = int(str(value))
                                    if frame_min_int > frame_max_int:
                                        # Adjust frame_min to be <= frame_max
                                        adjusted_frame_min = str(min(frame_max_int, 9216))
                                        ps["frame_min"] = adjusted_frame_min
                                        stream["frame_min"] = adjusted_frame_min
                                        # Update the table item if we're still in the same row
                                        frame_min_col = 4 + column_keys.index("frame_min")
                                        frame_min_item = self.stream_table.item(row_count, frame_min_col)
                                        if frame_min_item:
                                            frame_min_item.setText(adjusted_frame_min)
                                except (ValueError, TypeError):
                                    pass  # Skip if validation fails
                        
                        # For VLAN column: show actual VLAN ID if Tagged
                        elif key == "VLAN":
                            if value == "Tagged":
                                vlan_data = protocol_data.get("vlan", {}) or {}
                                vlan_id = vlan_data.get("vlan_id", "")
                                if vlan_id:
                                    value = str(vlan_id)
                                else:
                                    value = "Tagged"  # Fallback if vlan_id not found
                            # Keep "Untagged" or "Stacked" as-is
                        
                        # For L3 column: show actual IPv4 address if IPv4 is selected
                        elif key == "L3":
                            if value == "IPv4":
                                ipv4_data = protocol_data.get("ipv4", {}) or {}
                                src_ip = ipv4_data.get("ipv4_source", "")
                                dst_ip = ipv4_data.get("ipv4_destination", "")
                                if src_ip and dst_ip:
                                    value = f"{src_ip} → {dst_ip}"
                                elif src_ip:
                                    value = src_ip
                                elif dst_ip:
                                    value = dst_ip
                                # If no IPs found, keep "IPv4" as-is
                            elif value == "IPv6":
                                ipv6_data = protocol_data.get("ipv6", {}) or {}
                                src_ip6 = ipv6_data.get("ipv6_source", "")
                                dst_ip6 = ipv6_data.get("ipv6_destination", "")
                                if src_ip6 and dst_ip6:
                                    value = f"{src_ip6} → {dst_ip6}"
                                elif src_ip6:
                                    value = src_ip6
                                elif dst_ip6:
                                    value = dst_ip6
                                # If no IPs found, keep "IPv6" as-is

                        # Mask size cells that don't apply to the current Frame Type so the
                        # table can't show contradictory information (e.g. Min=64 + Max=1518
                        # alongside Fixed=64 when the frame type is Fixed).
                        current_frame_type = (
                            ps.get("frame_type") or stream.get("frame_type") or "Fixed"
                        )
                        cell_disabled = False
                        why_not = f"Not applicable when Frame Type is {current_frame_type}"
                        if recorded and key not in ("details", "rate"):
                            value = "PCAP file" if key == "frame_type" else "—"
                            cell_disabled = True
                            why_not = "The frames of the PCAP file are sent as they are"
                        elif current_frame_type == "Fixed" and key in ("frame_min", "frame_max"):
                            value = "—"
                            cell_disabled = True
                        elif current_frame_type in ("Random", "IMIX") and key == "frame_size":
                            value = "—"
                            cell_disabled = True

                        item = QTableWidgetItem(str(value))

                        if key == "frame_size" and not cell_disabled:
                            # (8) Fixed Size — editable when applicable
                            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsEditable)
                        elif cell_disabled:
                            # Greyed-out: enabled (so it renders) but not selectable/editable.
                            # Don't try to subtract flags via `&  ~Qt.ItemIsEditable` — PyQt5
                            # rejects the resulting int. Just set the bits we want.
                            item.setFlags(Qt.ItemIsEnabled)
                            item.setForeground(QColor("#9ca3af"))
                            item.setToolTip(why_not)
                        else:
                            # Read-only fields
                            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)

                        self.stream_table.setItem(row_count, col_index, item)

                    # (14) RX Port (read-only)
                    rx_item = QTableWidgetItem(rx_of(stream, port))
                    rx_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    self.stream_table.setItem(row_count, 14, rx_item)

                    # (15) Flow Tracking via combo (unified source)
                    flow_combo = QComboBox()
                    flow_combo.addItems(["Yes", "No"])
                    # Read flow_tracking_enabled from model (check both locations)
                    flow_flag = stream.get("flow_tracking_enabled")
                    if flow_flag is None:
                        flow_flag = ps.get("flow_tracking_enabled", False)
                    # Where nothing can be counted it says No, and the stream
                    # keeps the choice for another RX port.
                    no_loss = why_no_loss(port, rx_of(stream, port), stream)
                    flow_combo.setToolTip(no_loss)
                    flow_combo.setEnabled(not no_loss)
                    # Block signals while setting initial value to prevent handler from firing during refresh
                    flow_combo.blockSignals(True)
                    flow_combo.setCurrentText("Yes" if flow_flag and not no_loss else "No")
                    flow_combo.blockSignals(False)
                    # Use partial to bind stable row/port
                    flow_combo.currentTextChanged.connect(
                        partial(self.handle_flow_tracking_change, row=row_count, port=port)
                    )
                    self.stream_table.setCellWidget(row_count, 15, flow_combo)

                    # (16) Duration (read-only)
                    ends = QTableWidgetItem(duration_of(stream))
                    ends.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    self.stream_table.setItem(row_count, 16, ends)

                    row_count += 1

            if row_count > 0:
                # print(f"Stream table updated with {row_count} rows and 16 columns.")
                
                # Restore selection after repopulating
                if selected_stream_ids:
                    selection_model = self.stream_table.selectionModel()
                    if selection_model:
                        from PyQt5.QtCore import QItemSelectionModel
                        for row in range(self.stream_table.rowCount()):
                            name_item = self.stream_table.item(row, 2)
                            if name_item:
                                stream_id = name_item.data(Qt.UserRole)
                                if stream_id and stream_id in selected_stream_ids:
                                    index = self.stream_table.model().index(row, 0)
                                    selection_model.select(index, QItemSelectionModel.Select | QItemSelectionModel.Rows)
            else:
                logger.debug("No valid streams to display for selected ports.")

            # Don't sync UI to model during refresh - handlers already update the model
            # sync_ui_to_stream_model() can overwrite user changes if called during refresh
            # It's only needed when explicitly syncing, not during automatic refreshes

        finally:
            self.stream_table.setRowCount(row_count)
            self.fit_stream_columns()
            # Re-enable signals and clear the population guard
            self.stream_table.blockSignals(False)
            self._populating_table = False
            # Toggle empty-state overlay (lives on the StreamControl mixin)
            if hasattr(self, "update_stream_empty_state"):
                self.update_stream_empty_state()
            # Refresh the action-bar status chip (running / total). Lives
            # on the StreamControl mixin; guard in case of partial init.
            if hasattr(self, "_set_stream_count_chip"):
                try:
                    self._set_stream_count_chip(running_count, row_count)
                except Exception:
                    pass
            # v0.3.11: reapply the streams-table filter so it survives
            # this rebuild. Without this, a periodic refresh would
            # un-hide every row and the operator would see flickering
            # rows reappear each cycle while typing in the filter box.
            if hasattr(self, "_apply_stream_table_filter"):
                try:
                    self._apply_stream_table_filter()
                except Exception:
                    pass
            # print(f"[STREAM TABLE] Completed _do_update_stream_table() - set _populating_table to False")

    # ──────────────────────────────────────────────────────────────────
    # Incremental in-place status refresh (0.2.57).
    #
    # The stream table's columns are all configuration (Interface, Name,
    # Enabled, Frame Type, sizes, L1/L2/L3/L4, VLAN, RX Port, Flow
    # Tracking). The ONLY thing that periodically changes due to a stats
    # poll is the col-0 Status icon. Yet `_do_update_stream_table` was
    # called from the every-2s stats poll, doing a full setRowCount(0) +
    # re-setItem of every cell of every row just to repaint one icon.
    # That full rebuild — interacting with selection / inline edit /
    # display-derived key lookups — is what produced the four shipped
    # regressions (Delete 0.2.51, Copy 0.2.53, Paste 0.2.54,
    # Start-All 0.2.55).
    #
    # This method does the periodic refresh in place: it iterates current
    # rows, identifies each row by the stream_id stashed at
    # Qt.UserRole on the Name cell, and updates ONLY the col-0 Status
    # cell when the underlying status changes. No setRowCount, no
    # display-derived key reconstruction, no selection wipe, no
    # interference with open editors. Structural changes
    # (add/edit/remove/apply/start/stop) still flow through
    # `_do_update_stream_table`.
    #
    # A per-instance `_stream_status_pushed: {stream_id: color}` cache
    # avoids spurious setItem calls when nothing has changed.
    # ──────────────────────────────────────────────────────────────────
    _STATUS_TO_COLOR = {"running": "green", "rx_tracking": "blue"}
    _COLOR_TO_LABEL = {"green": "Running", "blue": "Tracking RX", "red": "Stopped",
                       "gray": "Server offline", "yellow": "Waiting for the server"}

    def _refresh_stream_status_in_place(self):
        """Repaint the col-0 Status icon for every row whose stream's
        status has changed since the last push. No-op for unchanged rows.

        Replaces the full-table rebuild the periodic stats poll used to
        do. Safe to call while the user is interacting (selecting a row
        or inline-editing a cell on another column).
        """
        table = getattr(self, "stream_table", None)
        if table is None:
            return

        pushed = getattr(self, "_stream_status_pushed", None)
        if pushed is None:
            pushed = {}
            self._stream_status_pushed = pushed

        # Index streams by id once (avoid O(R * N_streams) scans).
        by_sid = {}
        offline_sids = set()
        offline_tg_ids = self._offline_tg_ids()
        for port, stream_list in getattr(self, "streams", {}).items():
            for s in stream_list:
                sid = s.get("stream_id")
                if sid:
                    by_sid[sid] = s
                    if port.split(" - ")[0] in offline_tg_ids:
                        offline_sids.add(sid)

        # v0.5.392 (audit streams H5): TTL-ish prune of the
        # `pushed` cache. Pre-fix, entries were only ever ADDED
        # (line ~1429 sets pushed[sid] = color); deleted streams
        # left stale entries forever, so on a client running for
        # days across many stream create/delete cycles the cache
        # grew monotonically. Fix: drop keys whose stream_id is
        # no longer in `by_sid` — those streams are gone, their
        # cached color has no meaning. Cheap: `by_sid` was just
        # built above so the set-diff is O(cache_size) and
        # runs only when the cache exceeds a soft cap (400) so
        # the small-N common case is a no-op.
        if len(pushed) > 400:
            try:
                _stale = set(pushed.keys()) - set(by_sid.keys())
                if _stale:
                    for _sid in _stale:
                        pushed.pop(_sid, None)
                    logger.debug(
                        f"[STATUS-CACHE] pruned {len(_stale)} stale "
                        f"stream_ids from _stream_status_pushed "
                        f"(v0.5.392 audit streams H5)"
                    )
            except Exception as _prune_exc:
                logger.debug(f"[STATUS-CACHE] prune skipped: {_prune_exc}")

        # Block itemChanged so any setItem below doesn't fire
        # handle_inline_edit (col 0 isn't editable; this is belt-and-
        # suspenders + matches the pattern in _do_update_stream_table).
        was_blocked = table.signalsBlocked()
        table.blockSignals(True)
        try:
            from utils.qicon_loader import status_dot_icon

            # v0.5.404 (audit stats-U3): consult the same
            # _stopped_confirm_count hysteresis cache that
            # update_per_stream_statistics uses.
            # v0.5.405 (audit stats-W4): also consult the
            # _client_stopped_streams pin so operator-initiated
            # stops force red immediately (within grace window),
            # regardless of what stream["status"] currently says
            # (which may not have been updated yet by the poll).
            _confirms_ro = getattr(self, "_stopped_confirm_count", None) or {}
            _STOPPED_CONFIRM_THRESHOLD_RO = 3
            _pinned_ro = getattr(self, "_client_stopped_streams", None) or {}
            # v0.5.410 (audit stream-AA1): indefinite grace.
            _GRACE_S_RO = float("inf")
            import time as _time_ro
            _now_ro = _time_ro.monotonic()
            shown, repainted = [], False
            for row in range(table.rowCount()):
                name_item = table.item(row, 2)
                if name_item is None:
                    continue
                sid = name_item.data(Qt.UserRole)
                if not sid:
                    continue
                stream = by_sid.get(sid)
                if stream is None:
                    # Row exists for a stream no longer in self.streams —
                    # leave it alone; a structural refresh will reconcile.
                    continue
                shown.append(sid)
                status = stream.get("status", "stopped")
                color = self._STATUS_TO_COLOR.get(status, "red")
                # v0.5.405 (audit stats-W4): if operator recently
                # clicked Stop for this sid, force red immediately
                # regardless of stream["status"]. Overrides both
                # J2 counter-advance (in the poll path) and the
                # U3 hysteresis gate (below). Skips the pin AFTER
                # its grace window expires.
                _pin_ts = _pinned_ro.get(sid)
                if _pin_ts is not None and (_now_ro - _pin_ts) < _GRACE_S_RO:
                    color = "red"
                if sid in offline_sids:
                    color = "gray"  # nobody knows what it does now
                elif sid in (self.__dict__.get("_in_flight_stream_ids") or ()):
                    continue        # yellow until the server has answered
                # U3 gate: refuse to flip green→red unless the
                # confirm-count agrees the stream is REALLY stopped.
                # W4 exception: if we're in the client-stop pin
                # window, we WANT the flip — don't gate it.
                if (color == "red"
                        and pushed.get(sid) in ("green", "blue")
                        and (_pin_ts is None or (_now_ro - _pin_ts) >= _GRACE_S_RO)):
                    if _confirms_ro.get(sid, 0) < _STOPPED_CONFIRM_THRESHOLD_RO:
                        logger.debug(
                            f"[STATUS-IN-PLACE] sid={sid} "
                            f"status='{status}' would flip red but "
                            f"confirm-count {_confirms_ro.get(sid, 0)}/"
                            f"{_STOPPED_CONFIRM_THRESHOLD_RO} — "
                            f"keeping '{pushed.get(sid)}'"
                        )
                        continue
                if pushed.get(sid) == color:
                    continue   # nothing to do
                try:
                    item = QTableWidgetItem()
                    item.setIcon(status_dot_icon(color, 14))
                    item.setFlags(Qt.ItemIsEnabled)
                    label = self._COLOR_TO_LABEL.get(color, "Stopped")
                    item.setToolTip(label)
                    item.setData(Qt.AccessibleTextRole, label)
                    table.setItem(row, 0, item)
                    pushed[sid] = color
                    repainted = True
                except Exception as e:
                    logger.warning(
                        f"[STATUS-IN-PLACE] sid={sid} row={row} failed: {e}"
                    )
            if repainted and hasattr(self, "_set_stream_count_chip"):
                self._set_stream_count_chip(
                    sum(pushed.get(sid) == "green" for sid in shown), table.rowCount())
        finally:
            table.blockSignals(was_blocked)

    def on_server_tree_selection_changed(self):
        if not hasattr(self, "main_window"):
            return
        if not hasattr(self.main_window, "devices_tab"):
            return
        if not hasattr(self.main_window, "all_devices"):
            return

        # Trigger table refresh with correct filtered data
        self.main_window.devices_tab.update_device_table(self.main_window.all_devices)

    @staticmethod
    def _tree_key(item):
        """(address of the server, name of the port or "")."""
        server = item.parent()
        return (server.text(1), item.text(0).strip()) if server else (item.text(1), "")

    def update_server_tree(self):
        """Update the server tree with servers and their ports."""
        # Prevent recursive refreshes - if we're already updating, skip
        if hasattr(self, "_updating_server_tree") and self._updating_server_tree:
            return
        self._updating_server_tree = True
        
        # OPTIMIZATION: Remember current selection before clearing tree to restore it after update
        # This prevents selection from jumping to TG when user had selected an interface
        current_selection = []
        # Only preserve selection if explicitly requested (via _preserve_selection flag)
        should_preserve = hasattr(self, "_preserve_selection") and self._preserve_selection
        if should_preserve:
            for item in self.server_tree.selectedItems():
                parent = item.parent()
                if parent:
                    # Interface (port) selected
                    server_address = parent.text(1)
                    interface_name = item.text(0).strip()
                    current_selection.append(("interface", server_address, interface_name))
                else:
                    # TG (server) selected
                    server_address = item.text(1)
                    current_selection.append(("server", server_address, None))

        # v0.5.388 (audit devices-tab D5): capture scroll position
        # + expanded-item set + current selection BEFORE clear.
        # Pre-fix, this method unconditionally cleared the tree
        # every refresh — scroll snapped to top, every expanded
        # chassis re-collapsed, the operator lost their place.
        # Auto-select tail code (below at ~:1729) then hijacked
        # the current selection to the first checked TG, blowing
        # away whatever the operator had chosen. Fix: snapshot
        # (scroll, expanded server_addrs, currently-selected key)
        # and restore after rebuild; auto-select tail code is
        # gated behind should_preserve/_first_populate flag so it
        # fires ONLY on the initial population.
        _scroll_pos = 0
        _expanded_addrs = set()
        _sel_key = None  # (kind, server_addr, iface_name_or_None)
        try:
            _vs = self.server_tree.verticalScrollBar()
            if _vs is not None:
                _scroll_pos = _vs.value()
        except Exception:
            _scroll_pos = 0
        try:
            for _i in range(self.server_tree.topLevelItemCount()):
                _it = self.server_tree.topLevelItem(_i)
                if _it is not None and _it.isExpanded():
                    _expanded_addrs.add(_it.text(1))
        except Exception:
            _expanded_addrs = set()
        try:
            _cur = self.server_tree.currentItem()
            if _cur is not None:
                _p = _cur.parent()
                if _p is None:
                    _sel_key = ("server", _cur.text(1), None)
                else:
                    _sel_key = ("interface", _p.text(1), _cur.text(0).strip())
        except Exception:
            _sel_key = None
        selected = {self._tree_key(item) for item in self.server_tree.selectedItems()}

        # Block signals during tree update to prevent cascading selection change events
        # This is safer than disconnect/connect and automatically restores signals
        self.server_tree.blockSignals(True)

        self.server_tree.clear()  # Clear the tree before updating

        if not self.server_interfaces:
            # Clear the update flag and restore signals before returning
            self._updating_server_tree = False
            self.server_tree.blockSignals(False)
            return  # Do not add dummy placeholders

        for i, server in enumerate(self.server_interfaces):
            tg_id = f"TG {server['tg_id']}"
            server_address = server["address"]

            # Create TG ID with status icon on the left using a widget
            is_online = server.get("online", True)
            
            # Create a widget for TG ID column with status icon
            tg_id_widget = QWidget()
            tg_id_layout = QHBoxLayout(tg_id_widget)
            tg_id_layout.setContentsMargins(2, 0, 2, 0)
            tg_id_layout.setSpacing(6)
            
            # Status icon label (icon-based, consistent with Streams table)
            status_label = QLabel()
            status_icon = QIcon(r_icon("icons/green_dot.png" if is_online else "icons/red_dot.png"))
            status_pixmap = status_icon.pixmap(12, 12)  # Reduced icon size for better fit
            status_label.setPixmap(status_pixmap)
            status_label.setFixedSize(14, 14)  # Slightly larger to accommodate icon with padding
            status_label.setAlignment(Qt.AlignCenter)
            status_label.setToolTip("Online" if is_online else "Offline")
            tg_id_layout.addWidget(status_label)
            
            # TG ID text label
            tg_id_text_label = QLabel(tg_id)
            tg_id_text_label.setObjectName("serverName")
            self.server_tree.colour_name(tg_id_text_label)
            tg_id_layout.addWidget(tg_id_text_label)
            tg_id_layout.addStretch()
            
            server_item = QTreeWidgetItem(["", server_address, ""])
            server_item.setData(0, Qt.UserRole, tg_id)
            # Hover tooltip surfaces the full address even when the column is too narrow.
            online_label = "Online" if is_online else "Offline"
            server_item.setToolTip(1, f"{server_address}  ({online_label})")
            self.server_tree.addTopLevelItem(server_item)
            # Set the widget for TG ID column (column 0)
            self.server_tree.setItemWidget(server_item, 0, tg_id_widget)
            
            # Store status label and item for later updates
            server["status_label_widget"] = status_label
            server["status_item"] = server_item
            # Re-apply via the 3-state renderer so a previously-learned
            # health verdict (green/amber) survives this tree rebuild.
            self._update_server_led(server)

            # Checkbox to select server
            checkbox = QCheckBox()
            checkbox.setChecked(server in self.selected_servers)
            checkbox.setFixedSize(24, ROW_HEIGHT)   # so that the box is in the middle
            checkbox.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

            from functools import partial  # ensure this import is at the top

            checkbox.stateChanged.connect(
                partial(self.on_server_checkbox_state_changed, server_address)
            )
            self.server_tree.setItemWidget(server_item, 2, checkbox)

            # Store status info for later updates
            server["status_item"] = server_item  # Store reference for status updates
            server["is_online"] = is_online

            if not is_online:
                continue

            # Use stored interfaces if available, otherwise fetch them
            interfaces = server.get("interfaces")
            if interfaces is None:
                # Defer interface fetching to avoid blocking UI during startup
                # Use cached interfaces if available, otherwise mark as pending
                if server.get("interfaces"):
                    interfaces = server["interfaces"]
                    logger.debug(f"[SERVER TREE] Using cached interfaces for {server_address}")
                else:
                    # v0.5.402 (audit startup S4): don't flip
                    # `online` to False here. Pre-fix, the tree
                    # render pessimistically marked every uncached
                    # server as offline (red dot), then the async
                    # probe below would flip it back to green when
                    # it landed 100-2000 ms later. On startup with N
                    # servers this produced an ugly "everything red
                    # → everything green" flash + the confusing
                    # implication that servers were down. Instead:
                    # trust whatever `server["online"]` already
                    # holds (usually True from session.json, or the
                    # last-known state). The probe result will
                    # correct it if wrong. Icon still gets set below
                    # via the existing render path.
                    if "online" not in server:
                        server["online"] = True
                    self.update_server_status_icon(
                        server, bool(server.get("online", True))
                    )
                    # Schedule the iface fetch on a real worker thread.
                    # Previously this used QTimer.singleShot(50, ...) for
                    # a function named *_async, but QTimer fires on the
                    # Qt event loop = UI thread. The inner requests.get
                    # is synchronous, so an unreachable server froze the
                    # UI for the full 2s timeout per server. Move the
                    # HTTP work to a real QThread; signal back on
                    # completion so the UI-thread updates (icon + tree
                    # refresh) still run on the main thread.
                    from PyQt5.QtCore import QThread, pyqtSignal

                    class _FetchIfacesWorker(QThread):
                        done = pyqtSignal(bool, list)  # (ok, interfaces)

                        def __init__(self, url, conn_mgr):
                            super().__init__()
                            self._url = url
                            self._conn_mgr = conn_mgr

                        def run(self):
                            # v0.5.402 (audit startup S1 + S5): use
                            # quick_get, not the retry-adapter get.
                            # Pre-fix, conn_mgr.get() went through the
                            # ConnectionManager's session which mounts
                            # a Retry(total=3, backoff_factor=1) adapter
                            # — that means every unreachable server
                            # burned ~7 s (1s + 2s + 4s exponential
                            # backoff on top of the 2 s per-attempt
                            # timeout) in this worker thread, even
                            # though the timeout kwarg was 2 s. Same
                            # class of bug the ConnectionManager.
                            # quick_get docstring explicitly documents
                            # as "the app-freeze operator reported
                            # after rebooting a server." Fix: call
                            # quick_get (or requests.get bypass) so
                            # this per-server probe finishes in one
                            # 2 s attempt on an unreachable host. On
                            # a 4-TG lab where 2 TGs are unreachable
                            # this cuts startup interface-fetch from
                            # ~14 s → ~2 s (parallel). S5: also log
                            # per-server wall time so a future retry-
                            # adapter regression surfaces in logs.
                            import time as _time
                            _t0 = _time.monotonic()
                            _ok = False
                            _ifaces = []
                            try:
                                if self._conn_mgr is not None and hasattr(self._conn_mgr, "quick_get"):
                                    r = self._conn_mgr.quick_get(
                                        f"{self._url}/api/interfaces",
                                        timeout=PORT_LIST_TIMEOUT
                                    )
                                else:
                                    r = requests.get(
                                        f"{self._url}/api/interfaces",
                                        timeout=PORT_LIST_TIMEOUT
                                    )
                                if r.status_code == 200:
                                    _ok = True
                                    _ifaces = _filter_internal_ifaces(r.json()) or []
                                else:
                                    logger.warning(
                                        f"[SERVER TREE] Server {self._url} returned status code: {r.status_code}"
                                    )
                            except Exception as exc:
                                logger.debug(
                                    f"[SERVER TREE] Probe failed for {self._url}: {exc}"
                                )
                            _dt = _time.monotonic() - _t0
                            logger.info(
                                f"[SERVER TREE] Probe {self._url}: "
                                f"{'ok' if _ok else 'fail'} in {_dt*1000:.0f} ms"
                            )
                            self.done.emit(_ok, _ifaces)

                    conn_mgr = getattr(self, "connection_manager", None)
                    worker = _FetchIfacesWorker(server_address, conn_mgr)
                    # Permanent keepalive — see _keepalive_worker in
                    # menu_actions.py for why setParent/deleteLater don't
                    # suffice on PyQt5 5.15.11 + Python 3.14.
                    self._keepalive_worker(worker)

                    def _on_done(ok, ifaces, srv=server, addr=server_address, w=worker):
                        if ok:
                            srv["interfaces"] = ifaces
                            srv["online"] = True
                            self.update_server_status_icon(srv, True)
                            if hasattr(self, "update_server_tree"):
                                QTimer.singleShot(0, self.update_server_tree)
                            logger.info(
                                f"[SERVER TREE] Fetched {len(ifaces)} interfaces from {addr} (async)"
                            )
                        else:
                            srv["online"] = False
                            self.update_server_status_icon(srv, False)

                    worker.done.connect(_on_done)
                    worker.start()
                    continue  # Skip this server for now, will be updated asynchronously
            
            if interfaces:
                    # The stored list is as old as the last refresh.
                    live = {p.get("name"): p.get("status") for p in
                            (getattr(self, "_live_ports", None) or {}).get(server_address, [])}
                    # Track added interface names to prevent duplicates
                    added_interfaces = set()
                    
                    for interface in interfaces:
                        port_name = interface['name']
                        interface_status = live.get(port_name) or interface.get('status', 'up')
                        full_interface_name = f"{tg_id} - {port_name}"  # Removed "Port:" prefix

                        if full_interface_name in self.removed_interfaces:
                            continue  # ✅ Skip previously removed interfaces
                        
                        # Skip if we've already added this interface name (deduplication)
                        if port_name in added_interfaces:
                            continue
                        
                        added_interfaces.add(port_name)

                        server_item.addChild(self._make_port_item(port_name, interface_status))

            server["online"] = True
            self.update_server_status_icon(server, True)
        
        # OPTIMIZATION: Restore previous selection if it was preserved
        if current_selection and should_preserve:
            try:
                for selection_type, sel_server_address, interface_name in current_selection:
                    # Normalize addresses for comparison
                    normalized_sel_address = sel_server_address
                    if not normalized_sel_address.startswith(("http://", "https://")):
                        normalized_sel_address = f"http://{normalized_sel_address}"
                    
                    # Find the server item by address
                    for i in range(self.server_tree.topLevelItemCount()):
                        top_item = self.server_tree.topLevelItem(i)
                        item_address = top_item.text(1)
                        normalized_item_address = item_address
                        if not normalized_item_address.startswith(("http://", "https://")):
                            normalized_item_address = f"http://{normalized_item_address}"
                        
                        if normalized_item_address == normalized_sel_address or normalized_item_address == normalized_sel_address.replace("http://", "").replace("https://", ""):
                            # Expand the server item to show interfaces
                            top_item.setExpanded(True)
                            
                            if selection_type == "interface" and interface_name:
                                # Restore interface selection - find the specific interface
                                for j in range(top_item.childCount()):
                                    child_item = top_item.child(j)
                                    child_text = child_item.text(0).strip()
                                    # Remove any icon/prefix from comparison
                                    if child_text == interface_name or child_text.endswith(interface_name):
                                        child_item.setSelected(True)
                                        self.server_tree.setCurrentItem(child_item)
                                        break
                                else:
                                    # Interface not found, fall back to server selection
                                    top_item.setSelected(True)
                                    self.server_tree.setCurrentItem(top_item)
                            else:
                                # Restore server (TG) selection
                                top_item.setSelected(True)
                                self.server_tree.setCurrentItem(top_item)
                            break
            except Exception as e:
                logger.error(f"[SERVER TREE] Error restoring selection: {e}")
        
        # Restore signals after tree is rebuilt and selection is restored
        self.server_tree.blockSignals(False)
        
        # v0.5.388 (audit devices-tab D5): restore expanded chassis
        # + selection + scroll position captured above. Restore
        # order matters: expand first (changes item heights), then
        # set selection, then restore scroll.
        try:
            for _i in range(self.server_tree.topLevelItemCount()):
                _it = self.server_tree.topLevelItem(_i)
                if _it is not None and _it.text(1) in _expanded_addrs:
                    _it.setExpanded(True)
        except Exception:
            pass
        self._fit_server_tree_columns()
        # v0.5.388 (D5): re-select the previously-selected item if
        # it still exists. Preserves the operator's current
        # selection through routine refreshes.
        # v0.5.394 (audit K4): pair setCurrentItem with setSelected +
        # scrollToItem + setFocus, and re-anchor the selectionModel's
        # currentIndex explicitly. Pre-fix, keyboard users lost the
        # focus rectangle when the tree was cleared, so arrow-key
        # navigation drifted to the wrong row after a refresh even
        # though setCurrentItem had "restored" selection. Also match
        # the shape of the older should_preserve branch which already
        # called setSelected(True), so both restoration paths look the
        # same.
        _restored_sel = False
        _restored_item = None
        if _sel_key is not None:
            try:
                _kind, _addr, _iface = _sel_key
                for _i in range(self.server_tree.topLevelItemCount()):
                    _it = self.server_tree.topLevelItem(_i)
                    if _it is None or _it.text(1) != _addr:
                        continue
                    if _kind == "server":
                        self.server_tree.setCurrentItem(_it)
                        _it.setSelected(True)
                        _restored_item = _it
                        _restored_sel = True
                    else:
                        for _c in range(_it.childCount()):
                            _ch = _it.child(_c)
                            if _ch is not None and _ch.text(0).strip() == _iface:
                                self.server_tree.setCurrentItem(_ch)
                                _ch.setSelected(True)
                                _restored_item = _ch
                                _restored_sel = True
                                break
                    break
            except Exception:
                _restored_sel = False
                _restored_item = None
        # Re-anchor keyboard focus + bring the row into view so arrow
        # keys resume from the right place. Wrapped so a partially-
        # torn-down tree during shutdown doesn't crash the refresh.
        if _restored_item is not None:
            try:
                self.server_tree.scrollToItem(_restored_item)
            except Exception:
                pass
            try:
                from PyQt5.QtCore import QItemSelectionModel
                _idx = self.server_tree.indexFromItem(_restored_item, 0)
                if _idx is not None and _idx.isValid():
                    self.server_tree.selectionModel().setCurrentIndex(
                        _idx,
                        QItemSelectionModel.SelectCurrent
                        | QItemSelectionModel.Rows,
                    )
            except Exception:
                pass
            try:
                # Only steal focus if the tree itself was previously
                # the focus owner — don't yank focus out of a form
                # the operator is currently typing into.
                _focus = None
                try:
                    from PyQt5.QtWidgets import QApplication
                    _focus = QApplication.focusWidget()
                except Exception:
                    _focus = None
                if _focus is self.server_tree:
                    self.server_tree.setFocus()
            except Exception:
                pass
        if selected:
            # Several ports can be selected, and the row of the keyboard need
            # not be one of them.
            for top in map(self.server_tree.topLevelItem,
                           range(self.server_tree.topLevelItemCount())):
                for item in (top, *map(top.child, range(top.childCount()))):
                    if item.isSelected() != (self._tree_key(item) in selected):
                        item.setSelected(not item.isSelected())

        # v0.5.388 (D5): auto-select first checked TG ONLY on
        # first population (or when should_preserve is False AND
        # we didn't already restore a prior selection). Pre-fix,
        # this hijacked the operator's current selection on
        # EVERY refresh — an SSE reload while they were viewing a
        # non-primary TG would jump them back to the first one.
        _first_populate = not getattr(self, "_server_tree_populated_once", False)
        self._server_tree_populated_once = True
        if _first_populate and not _restored_sel and hasattr(self, "selected_servers") and self.selected_servers:
            # Select the first selected server's TG item in the tree
            first_selected = self.selected_servers[0]
            selected_address = first_selected.get("address")
            for i in range(self.server_tree.topLevelItemCount()):
                item = self.server_tree.topLevelItem(i)
                if item.text(1) == selected_address:
                    # Select this TG item to trigger selection change handler
                    self.server_tree.setCurrentItem(item)
                    # Trigger selection change handler manually to update tables
                    # QTimer is imported at module level, use it directly
                    def trigger_selection_change():
                        self._on_server_selection_changed_combined()
                    QTimer.singleShot(50, trigger_selection_change)
                    break

        self._filter_ports()

        # v0.5.388 (D5): restore scroll position AFTER expand +
        # selection (both change item layout).
        try:
            _vs = self.server_tree.verticalScrollBar()
            if _vs is not None and _scroll_pos > 0:
                _vs.setValue(_scroll_pos)
        except Exception:
            pass

        # Clear the update flag
        self._updating_server_tree = False

        # Clear preserve_selection flag if it was set
        if hasattr(self, "_preserve_selection"):
            self._preserve_selection = False

        logger.debug(f"Tree widget updated with {len(self.server_interfaces)} servers")
    '''def update_server_status_icon(self, server, is_online):
        """Helper to update status icon based on online state."""
        status_label = server.get("status_label_widget")
        if status_label:
            icon_path = "resources/icons/green_dot.png" if is_online else "resources/icons/red_dot.png"
            pixmap = QPixmap(icon_path).scaled(16, 16, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            status_label.setPixmap(pixmap)
            status_label.repaint()  # ✅ Force visual refresh'''

    def update_server_status_icon(self, server, is_online):
        """Update the TG status icon on reachability change. Delegates to
        the 3-state renderer so a known health verdict (green vs amber) is
        preserved when the server is online. What the user marked offline stays
        so, also when it answers."""
        is_online = is_online and not server.get("kept_offline")
        server["is_online"] = is_online
        server["online"] = is_online
        self._update_server_led(server)

    def _update_server_led(self, server):
        """Render the TG status LED with three states:
          • red    — unreachable (offline)
          • amber   (yellow_dot) — reachable but DEGRADED (Flask up, a
            subsystem is unhealthy; tooltip lists the issues)
          • green  — reachable and healthy

        Reachability (online/offline) is owned by the interface-fetch /
        retry probes; the health verdict (degraded) is learned by
        poll_server_health from /api/admin/health. Both feed this single
        renderer so the LED never disagrees with itself.

        v0.3.9: when the server transitions to offline, the previously-
        rendered iface children kept showing their LAST-KNOWN green /
        red dots from the stale cache — operator saw "TG 1 offline"
        next to "eno8303 ✓ up" which is nonsense (we can't measure
        the link state of an iface on a server we can't reach). After
        the LED update, walk the children and cascade the offline
        state down so the dots agree with the parent verdict.
        """
        status_label = server.get("status_label_widget")
        if not status_label:
            return
        online = bool(server.get("online", server.get("is_online", False)))
        if not online:
            icon_path = "icons/red_dot.png"
            tip = ("Marked offline. Server > Make Selected Servers Online ends this"
                   if server.get("kept_offline") else
                   "Login needed: Server > Add TGEN Chassis, enter the token"
                   if server.get("needs_login") else "Offline")
            if getattr(self, "make_server_online_action", None):
                self.make_server_online_action.setEnabled(True)
        elif (server.get("health") == "degraded"):
            issues = server.get("health_issues") or []
            tip = "Degraded — " + "; ".join(issues) if issues else "Degraded"
            icon_path = "icons/yellow_dot.png"
        else:
            icon_path, tip = "icons/green_dot.png", "Online"
        try:
            status_label.setPixmap(QIcon(r_icon(icon_path)).pixmap(12, 12))
            status_label.setToolTip(tip)
        except Exception as exc:
            logger.debug(f"[SERVER TREE] LED update failed: {exc}")
            return
        # Keep the tree-item column-1 hover tooltip in sync.
        server_address = server.get("address", "")
        if server_address:
            try:
                for i in range(self.server_tree.topLevelItemCount()):
                    item = self.server_tree.topLevelItem(i)
                    if item.text(1) == server_address:
                        item.setToolTip(1, f"{server_address}  ({tip})")
                        break
            except Exception as exc:
                logger.debug(f"[SERVER TREE] tooltip refresh failed for {server_address}: {exc}")
        # v0.3.9: cascade offline → child ifaces. On online (green or
        # amber) we don't touch children — the next /api/interfaces
        # poll repopulates from authoritative state.
        if not online:
            try:
                self._cascade_offline_to_iface_children(server)
            except Exception as exc:
                logger.debug(
                    f"[SERVER TREE] iface cascade failed for "
                    f"{server_address}: {exc}"
                )
        self._show_streams_of_servers()

    def _paint_port_item(self, port_item, status):
        """The dot and tip of a port in the tree, for the link state from
        /api/interfaces. Does nothing when they are right already."""
        name = port_item.text(0)
        icon, state = (("icons/red_dot.png", "Down") if status == "down"
                       else ("icons/green_dot.png", "Up"))
        if status == "DPDK":    # bound: streams can use it, Linux can not
            state = "Used by DPDK. Linux cannot use it until you unbind it."
        port_item.setText(1, status if status == "DPDK" else "")
        if port_item.toolTip(0) == f"{name} - {state}":
            return
        # Scale icon to smaller size (12x12)
        port_item.setIcon(0, QIcon(QIcon(r_icon(icon)).pixmap(12, 12)))
        port_item.setToolTip(0, f"{name} - {state}")

    def _make_port_item(self, port_name, status):
        """A port's line in the tree, with its state as an icon."""
        port_item = QTreeWidgetItem([port_name, ""])
        self._paint_port_item(port_item, status)
        font = port_item.font(0)
        font.setPointSize(12)
        font.setWeight(QFont.Medium)
        port_item.setFont(0, font)
        return port_item

    def show_port_states(self, server, interfaces):
        """Show the polled ports and their link states in the tree. Only the
        rows change, so the tree stays open and the selection stays."""
        # Each once: older servers list a tunnel once for each container.
        ports = list({p["name"]: p for p in _filter_internal_ifaces(interfaces) or []
                      if p.get("name")}.values())
        status = {p["name"]: p.get("status") for p in ports}
        server_item = server.get("status_item")
        if server_item is None:
            return
        try:
            for i in range(server_item.childCount()):
                port_item = server_item.child(i)
                if status.get(port_item.text(0)):
                    self._paint_port_item(port_item, status[port_item.text(0)])
            self._follow_ports(server, server_item, ports)
        except RuntimeError:
            pass  # the tree is being rebuilt, with the new states

    def _follow_ports(self, server, server_item, ports):
        """The tunnel of a device was still listed when the device was long
        gone, and a new port only came with a refresh by hand."""
        tg_id = server.get("tg_id")
        missing = self.__dict__.setdefault("_ports_not_seen", {})
        shown = {server_item.child(i).text(0): server_item.child(i)
                 for i in range(server_item.childCount())}
        there = {port["name"] for port in ports}
        for name, port_item in shown.items():
            key = (tg_id, name)
            if name in there or self.streams.get(f"TG {tg_id} - Port: {name}"):
                missing.pop(key, None)      # its streams can only be reached here
                continue
            missing[key] = missing.get(key, 0) + 1
            if missing[key] > 1:            # not only for the moment of a restart
                del missing[key]
                server_item.removeChild(port_item)
        removed = getattr(self, "removed_interfaces", ())
        new = [(place, port) for place, port in enumerate(ports)
               if port["name"] not in shown and f"TG {tg_id} - {port['name']}" not in removed]
        for place, port in new:
            server_item.insertChild(
                min(place, server_item.childCount()),
                self._make_port_item(port["name"], port.get("status") or "up"))
        if new:
            self._filter_ports()
        if server.get("interfaces") and {p.get("name") for p in server["interfaces"]} != there:
            kept = [p for p in server["interfaces"] if p.get("name") in shown
                    and p.get("name") not in there and self._has_port(server_item, p["name"])]
            server["interfaces"] = ports + kept

    @staticmethod
    def _has_port(server_item, name):
        return any(server_item.child(i).text(0) == name for i in range(server_item.childCount()))

    def _cascade_offline_to_iface_children(self, server):
        """v0.3.9: when a server goes offline, walk the iface child
        items under its tree node and switch every dot to red with a
        "server-offline" tooltip. Without this the children kept
        their last-known up/down state from the stale cache — operator
        screenshot showed "TG 1 offline" parent with mixed-color
        children below it, which is nonsense (we can't know any
        iface's state on a server we can't reach).

        Best-effort: no-op when the tree item isn't attached yet
        (race during first build) or when the server has no
        children stored. The next successful /api/interfaces poll
        rebuilds the children from authoritative state via
        ``update_server_tree``.
        """
        server_item = server.get("status_item")
        if server_item is None:
            return
        try:
            child_count = server_item.childCount()
        except Exception:
            return
        if child_count <= 0:
            return
        # Pre-build the cascade icon once instead of per-child.
        try:
            offline_icon = QIcon(
                QIcon(r_icon("icons/red_dot.png")).pixmap(12, 12)
            )
        except Exception:
            offline_icon = None
        for i in range(child_count):
            try:
                child = server_item.child(i)
                if child is None:
                    continue
                iface_name = child.text(0) or "(unknown iface)"
                if offline_icon is not None:
                    child.setIcon(0, offline_icon)
                # Explain the cascade so the operator doesn't think
                # the link itself went down — the server connection
                # did, and the iface state is therefore unknown.
                child.setToolTip(
                    0,
                    f"{iface_name} — server offline; iface state "
                    f"unknown (last-known status is stale)."
                )
            except Exception:
                # Defensive — a child mutation race is harmless;
                # next rebuild fixes it.
                continue

    # v0.5.16: number of consecutive /api/admin/health failures
    # before flipping a server to offline (LED red). With a 30s
    # poll cadence this is ~60 s of unreachability before the LED
    # changes — fast enough that a rebooting server (3-5 min) gets
    # detected well before it returns, slow enough to absorb transient
    # network blips without flicker.
    HEALTH_OFFLINE_AFTER_N_FAILURES = 2

    def poll_server_health(self, only_offline=False):
        """Periodic TGen service-health probe (fired by a timer in main.py).

        For each server, fetch /api/admin/health in a background thread.
        ``only_offline``: only from those that did not answer, which is more
        often, to see soon that they are back. A server that the user marked
        offline is not asked.

          * 200 + degraded=false → LED green (healthy)
          * 200 + degraded=true → LED amber (degraded subsystem)
          * non-200 / exception → counted toward health_fail_count;
            at N consecutive failures the server flips to offline (LED
            red). Reset to 0 on the next successful probe.

        v0.5.16 fix: previously the exception path just `pass`ed,
        leaving the LED green even when the server was unreachable
        (e.g. mid-reboot). Operator-reported: "after server reboot
        from the add tgen dialog, app started freezing intermittently
        and server status still shows green". The fail-count threshold
        below flips the LED to red after ~60s; stats pollers stop
        spamming the dead host because they filter on online=True.

        Also v0.5.16: uses ConnectionManager.quick_get() to skip the
        Retry(total=3, backoff=1) cycle — was 7+s/request blocking
        on a dead server.
        """
        try:
            # v0.5.285 (SERVER-A1): poll OFFLINE servers too so they
            # can auto-recover to green when reachable again. Pre-fix
            # only polled `online=True` servers — the "N consecutive
            # health failures → flip offline" transition then became
            # a one-way trip: once offline, no future poll would ever
            # re-check that server, so it stayed red forever even
            # after netgen-server came back up. Operator's split-
            # brain (server RED, devices under it GREEN) after
            # netgen-server restart during upgrade came from exactly
            # this — the health probe caught the mid-restart gap,
            # flipped offline, then never re-polled to see the
            # server recover. Meanwhile device pollers used their own
            # retry logic and correctly kept reporting devices up.
            servers = list(getattr(self, "server_interfaces", []) or [])
            if not servers:
                return
            conn_mgr = getattr(self, "connection_manager", None)
            from PyQt5.QtCore import QThread, pyqtSignal

            class _ServerHealthWorker(QThread):
                # (server_dict, health_json_or_None_on_failure, ok_bool)
                result = pyqtSignal(object, object, bool)

                def __init__(self, jobs, cm):
                    super().__init__()
                    self._jobs = jobs
                    self._cm = cm

                def run(self):
                    import requests as _rq
                    for srv, url in self._jobs:
                        try:
                            if self._cm is not None and hasattr(self._cm, "quick_get"):
                                r = self._cm.quick_get(f"{url}/api/admin/health", timeout=4)
                            elif self._cm is not None:
                                r = self._cm.get(f"{url}/api/admin/health", timeout=4)
                            else:
                                r = _rq.get(f"{url}/api/admin/health", timeout=4)
                            if r.status_code == 200:
                                self.result.emit(srv, r.json() or {}, True)
                            else:
                                self.result.emit(srv, {"status": r.status_code}, False)
                        except Exception:
                            # Connection refused / DNS / timeout — count
                            # as failure so the LED eventually flips.
                            self.result.emit(srv, None, False)

            jobs = [(s, s.get("address")) for s in servers
                    if s.get("address") and not s.get("kept_offline")
                    and not (only_offline and s.get("online"))]
            last = getattr(self, "_offline_check", None)
            if not jobs or only_offline and last is not None and last.isRunning():
                return
            worker = _ServerHealthWorker(jobs, conn_mgr)
            if only_offline:
                self._offline_check = worker
            try:
                from utils.qthread_keepalive import keep
                keep(worker)
            except Exception:
                pass
            worker.result.connect(self._apply_server_health)
            worker.start()
        except Exception as exc:
            logger.debug(f"[SERVER HEALTH] poll error: {exc}")

    def _apply_server_health(self, server, health, ok=True):
        """Main-thread slot: store the health verdict + refresh the LED.

        v0.5.16: third arg `ok` distinguishes a real 200 response from
        a failure (connection refused, timeout, non-200). On failure
        increment `health_fail_count`; flip offline at threshold.
        """
        try:
            if server.get("kept_offline"):
                return      # marked offline after the question
            asked_before = server.get("needs_login")
            server["needs_login"] = not ok and (health or {}).get("status") == 401
            if server["needs_login"] and not asked_before and hasattr(self, "statusBar"):
                self.statusBar().showMessage(
                    f"{server.get('address')} needs a login: Server > Add TGEN "
                    f"Chassis, enter the token", 15000)
            if not ok:
                # Failure — count toward offline threshold.
                cur = int(server.get("health_fail_count") or 0) + 1
                server["health_fail_count"] = cur
                if cur >= self.HEALTH_OFFLINE_AFTER_N_FAILURES:
                    if server.get("online"):
                        logger.info(
                            f"[SERVER HEALTH] {server.get('address')} "
                            f"unreachable {cur}× — flipping offline"
                        )
                        server["online"] = False
                        server["health"] = None
                        try:
                            self.update_server_status_icon(server, False)
                        except Exception as exc:
                            logger.debug(
                                f"[SERVER HEALTH] status icon update "
                                f"failed: {exc}"
                            )
                if bool(asked_before) != server["needs_login"]:
                    self._update_server_led(server)
                return
            # Success path — reset the fail counter + apply health.
            server["health_fail_count"] = 0
            # v0.5.285 (SERVER-A1): auto-recovery — an OFFLINE server
            # whose /api/admin/health now responds 200 is by definition
            # BACK online. Flip online=True so the LED goes red→green
            # (via _update_server_led). Pre-fix this branch never
            # updated `online`, so even after the poll succeeded the
            # LED stayed red because _update_server_led read
            # online=False. Log the recovery so operators see it.
            _was_offline = not server.get("online")
            if _was_offline:
                logger.info(
                    f"[SERVER HEALTH] {server.get('address')} "
                    f"responded healthy — flipping back online"
                )
                server["online"] = True
                server["is_online"] = True
            health = health or {}
            degraded = bool(health.get("degraded"))
            server["health"] = "degraded" if degraded else "healthy"
            server["health_issues"] = health.get("issues") or []
            server["netgen_version"] = health.get("netgen_version") or server.get("netgen_version")
            self._update_server_led(server)
            # A tree that was built while the server was away has no ports.
            server_item = server.get("status_item")
            if _was_offline and server_item is not None and not server_item.childCount():
                self._preserve_selection = True
                self._fetch_interfaces_async(server["address"], server)
        except Exception as exc:
            logger.debug(f"[SERVER HEALTH] apply error: {exc}")

    def retry_server_connection(self, server):
        """Retry connecting to the specified server in the background.

        Manual-retry path used by the "retry" UI affordance. Previously
        did `requests.get(timeout=2)` directly on the UI thread, so an
        offline server (which is exactly when this is invoked) froze
        the app for 2 s. Now does the probe on a QThread and applies
        the result via a signal back to the UI thread.
        """
        server_address = server["address"]
        server.pop("kept_offline", None)
        logger.info(f"Manually retrying connection to {server_address}...")

        from PyQt5.QtCore import QThread, pyqtSignal

        class _RetryWorker(QThread):
            done = pyqtSignal(bool, list)  # (ok, interfaces)

            def __init__(self, url, conn_mgr):
                super().__init__()
                self._url = url
                self._conn_mgr = conn_mgr

            def run(self):
                # v0.5.402 (audit startup S2): same fix as S1's
                # _FetchIfacesWorker — retry-adapter get() burns ~7 s
                # per unreachable server. Use quick_get so a single
                # 2 s attempt is the ceiling. This _RetryWorker path
                # fires on "make servers online" retry too, so the
                # same 7 s → 2 s speedup applies to that button.
                import time as _time
                _t0 = _time.monotonic()
                _ok = False
                _ifaces = []
                try:
                    if self._conn_mgr is not None and hasattr(self._conn_mgr, "quick_get"):
                        r = self._conn_mgr.quick_get(
                            f"{self._url}/api/interfaces",
                            timeout=PORT_LIST_TIMEOUT
                        )
                    else:
                        r = requests.get(
                            f"{self._url}/api/interfaces",
                            timeout=PORT_LIST_TIMEOUT
                        )
                    if r.status_code == 200:
                        _ok = True
                        _ifaces = _filter_internal_ifaces(r.json()) or []
                except Exception as exc:
                    logger.debug(f"Retry probe failed for {self._url}: {exc}")
                _dt = _time.monotonic() - _t0
                logger.info(
                    f"[SERVER TREE] Retry-probe {self._url}: "
                    f"{'ok' if _ok else 'fail'} in {_dt*1000:.0f} ms"
                )
                self.done.emit(_ok, _ifaces)

        conn_mgr = getattr(self, "connection_manager", None)
        worker = _RetryWorker(server_address, conn_mgr)
        # Permanent keepalive — see _keepalive_worker in menu_actions.py.
        self._keepalive_worker(worker)

        def _on_done(ok, ifaces, srv=server, addr=server_address):
            if ok:
                srv["online"] = True
                srv["interfaces"] = ifaces
                logger.info(f"Server {addr} is now online.")
                self.update_server_status_icon(srv, True)
                # Refresh ports only for this server item
                for i in range(self.server_tree.topLevelItemCount()):
                    item = self.server_tree.topLevelItem(i)
                    if item.text(1) == addr:
                        item.takeChildren()
                        for interface in ifaces:
                            port_name = interface["name"]
                            full_name = f"TG {srv['tg_id']} - {port_name}"
                            if full_name not in self.removed_interfaces:
                                port_item = QTreeWidgetItem([port_name, ""])
                                item.addChild(port_item)
                        self._filter_ports()
                        break
            else:
                logger.error(f"Still failed to connect to {addr}")
                srv["online"] = False
                self.update_server_status_icon(srv, False)

        worker.done.connect(_on_done)
        worker.start()

    def remove_selected_interface(self):
        """Remove the selected ports (interfaces) from the server tree."""
        selected_items = self.server_tree.selectedItems()
        if not selected_items:
            QMessageBox.warning(self, "No Selection", "Please select one or more ports to remove.")
            return

        removed_ports = []  # Track removed ports for feedback

        for item in selected_items:
            parent_item = item.parent()
            if parent_item:  # Only process child items (ports)
                # Extract TG ID from the custom widget in column 0
                tg_id_widget = self.server_tree.itemWidget(parent_item, 0)
                tg_id = None
                if tg_id_widget:
                    # Find the QLabel containing the TG ID text
                    tg_id_label = tg_id_widget.findChild(QLabel)
                    if tg_id_label:
                        tg_id = tg_id_label.text()  # TG ID (e.g., "TG 0")
                
                # Fallback: get from server_interfaces based on parent item index
                if not tg_id:
                    parent_index = self.server_tree.indexOfTopLevelItem(parent_item)
                    if parent_index >= 0 and parent_index < len(self.server_interfaces):
                        server = self.server_interfaces[parent_index]
                        tg_id = f"TG {server.get('tg_id', '0')}"
                
                if not tg_id:
                    continue  # Skip if we can't determine TG ID
                
                # Get port name (no bullet prefix since we use icons now)
                port_name = item.text(0)  # Interface name (e.g., "ens14f1")
                full_port_name = f"{tg_id} - {port_name}"

                # Add the full port name to removed interfaces
                self.removed_interfaces.add(full_port_name)
                removed_ports.append(full_port_name)

                # Remove the port from the tree
                index = parent_item.indexOfChild(item)
                if index >= 0:  # Ensure index is valid
                    parent_item.takeChild(index)

        self._filter_ports()
        if removed_ports:
            logger.info(f"Removed ports: {', '.join(removed_ports)}")
            # Session save removed - only save on explicit user action (Save Session menu or Apply button)
            """QMessageBox.information(
                self,
                "Ports Removed",
                f"The following ports were removed:\n{', '.join(removed_ports)}"
            )"""
        else:
            QMessageBox.warning(self, "No Ports Removed", "No valid ports were selected for removal.")
    
    def refresh_selected_server_interfaces(self):
        """Refresh the interface list for the selected server."""
        selected_items = self.server_tree.selectedItems()
        if not selected_items:
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.information(
                self,
                "No Selection",
                "Please select a server (TG ID) to refresh its interface list."
            )
            return
        
        # OPTIMIZATION: Remember what was originally selected (TG or interface) to restore exact selection
        original_selection = []
        for item in selected_items:
            parent = item.parent()
            if parent:
                # Interface (port) selected - remember both TG and interface name
                server_address = parent.text(1)
                interface_name = item.text(0).strip()
                original_selection.append(("interface", server_address, interface_name))
            else:
                # TG (server) selected
                server_address = item.text(1)
                original_selection.append(("server", server_address, None))
        
        # Get the selected server (parent item if a port is selected, or the item itself if server is selected)
        selected_item = selected_items[0]
        server_item = selected_item.parent() if selected_item.parent() else selected_item
        
        # Get server address from the selected server
        server_address = server_item.text(1)
        if not server_address:
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.warning(
                self,
                "Invalid Selection",
                "Could not determine server address from selection."
            )
            return
        
        # Normalize server address (ensure it has http:// prefix)
        if not server_address.startswith(("http://", "https://")):
            server_address = f"http://{server_address}"
        
        # Find the server in server_interfaces list and clear its cached interfaces
        server_found = False
        for server in self.server_interfaces:
            if server["address"] == server_address or server["address"] == server_address.replace("http://", "").replace("https://", ""):
                # Clear cached interfaces to force fresh fetch
                if "interfaces" in server:
                    del server["interfaces"]
                server_found = True
                logger.debug(f"[REFRESH INTERFACES] Cleared cached interfaces for server: {server_address}")
                break
        
        if not server_found:
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.warning(
                self,
                "Server Not Found",
                f"Could not find server {server_address} in the server list."
            )
            return
        
        # Refresh the entire server tree (this will fetch fresh interfaces from all servers)
        logger.info(f"[REFRESH INTERFACES] Refreshing interface list for server: {server_address}")
        
        # OPTIMIZATION: Tell update_server_tree to preserve selection (it will handle restoration)
        self._preserve_selection = True
        self.update_server_tree()
        
        # OPTIMIZATION: Restore exact original selection (TG or interface) instead of always selecting TG
        # Block signals during selection restoration to prevent triggering selection change handlers
        self.server_tree.blockSignals(True)
        try:
            for selection_type, sel_server_address, interface_name in original_selection:
                # Normalize addresses for comparison
                normalized_sel_address = sel_server_address
                if not normalized_sel_address.startswith(("http://", "https://")):
                    normalized_sel_address = f"http://{normalized_sel_address}"
                
                # Find the server item by address
                for i in range(self.server_tree.topLevelItemCount()):
                    top_item = self.server_tree.topLevelItem(i)
                    item_address = top_item.text(1)
                    normalized_item_address = item_address
                    if not normalized_item_address.startswith(("http://", "https://")):
                        normalized_item_address = f"http://{normalized_item_address}"
                    
                    if normalized_item_address == normalized_sel_address or normalized_item_address == normalized_sel_address.replace("http://", "").replace("https://", ""):
                        # Expand the server item to show interfaces
                        top_item.setExpanded(True)
                        
                        if selection_type == "interface" and interface_name:
                            # Restore interface selection - find the specific interface
                            for j in range(top_item.childCount()):
                                child_item = top_item.child(j)
                                child_text = child_item.text(0).strip()
                                # Remove any icon/prefix from comparison
                                if child_text == interface_name or child_text.endswith(interface_name):
                                    child_item.setSelected(True)
                                    self.server_tree.setCurrentItem(child_item)
                                    logger.debug(f"[REFRESH INTERFACES] Restored selection to interface: {interface_name} on {item_address}")
                                    break
                            else:
                                # Interface not found, fall back to server selection
                                top_item.setSelected(True)
                                self.server_tree.setCurrentItem(top_item)
                                logger.debug(f"[REFRESH INTERFACES] Interface {interface_name} not found, restored selection to server: {item_address}")
                        else:
                            # Restore server (TG) selection
                            top_item.setSelected(True)
                            self.server_tree.setCurrentItem(top_item)
                            logger.debug(f"[REFRESH INTERFACES] Restored selection to server: {item_address}")
                        break
        finally:
            # Always restore signals after selection restoration
            self.server_tree.blockSignals(False)
        self._show_selected()

    def reset_selected_interface(self):
        """Reset the selected interface on the server - removes all IPs, VLANs, and devices."""
        selected_items = self.server_tree.selectedItems()
        if not selected_items:
            QMessageBox.warning(self, "No Selection", "Please select one or more interfaces to reset.")
            return
        
        # The server of each port, in plain values: while the requests run the
        # tree can be rebuilt, and then its items are gone.
        targets = []  # [(server address, "TG n - port", port)]
        for item in selected_items:
            parent_item = item.parent()
            if not parent_item:  # a server, not a port
                continue
            address = parent_item.text(1)
            server = next((s for s in self.server_interfaces
                           if s.get("address") == address), None)
            if server:
                port_name = item.text(0).strip()
                targets.append((address, f"TG {server.get('tg_id', '0')} - {port_name}",
                                port_name))

        if not targets:
            QMessageBox.warning(self, "Invalid Selection", "Please select interface(s), not server(s).")
            return
        
        # Confirm reset
        listed = "\n".join(f"  • {label}" for _, label, _ in targets)
        reply = QMessageBox.question(
            self, 
            "Confirm Interface Reset", 
            f"Are you sure you want to reset {len(targets)} selected interface(s)?\n\n"
            f"{listed}\n\n"
            f"This will:\n"
            f"- Remove all IP addresses from the interface(s)\n"
            f"- Remove all VLAN interfaces associated with the interface(s)\n"
            f"- Remove all devices associated with the interface(s) from server and database\n"
            f"- Stop and remove FRR containers for affected devices\n\n"
            f"This action cannot be undone!",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )
        
        if reply != QMessageBox.Yes:
            return
        
        # Process each selected interface
        reset_results = []
        errors = []
        
        self.reset_interface_button.setEnabled(False)  # a second click would ask again
        try:
            for server_url, label, port_name in targets:
                try:
                    # Normalize interface name - extract base interface
                    base_interface = port_name
                    if ":" in base_interface:
                        base_interface = base_interface.rsplit(":", 1)[-1].strip()
                    
                    logger.info(f"[INTERFACE RESET] Resetting '{label}' on {server_url}")
                    
                    # Call the reset API
                    reset_payload = {
                        "interface": base_interface,
                        "remove_vlans": True,
                        "cleanup_physical": True
                    }
                    
                    response = self._post_off_window(
                        f"{server_url}/api/interface/reset", reset_payload, timeout=30)
                    
                    if response.status_code == 200:
                        result_data = response.json()
                        if result_data.get("success"):
                            reset_results.append(f"{label}: {result_data.get('message', 'Reset successful')}")
                            logger.info(f"Interface '{label}' reset successfully")
                        else:
                            error_msg = result_data.get("message", "Unknown error")
                            errors.append(f"{label}: {error_msg}")
                            logger.warning(f"Interface '{label}' reset failed: {error_msg}")
                    else:
                        error_msg = response_reason(response)
                        errors.append(f"{label}: {error_msg}")
                        logger.error(f"Interface '{label}' reset failed: {error_msg}")

                except Exception as e:
                    errors.append(f"{label}: Error: {e}")
                    logger.error(f"Exception resetting interface '{label}': {e}")
        finally:
            self.reset_interface_button.setEnabled(True)
        
        # Show results
        if reset_results:
            success_msg = f"Successfully reset {len(reset_results)} interface(s):\n" + "\n".join(reset_results)
            if errors:
                error_msg = f"\n\nErrors ({len(errors)}):\n" + "\n".join(errors)
                QMessageBox.warning(self, "Interface Reset Results", success_msg + error_msg)
            else:
                QMessageBox.information(self, "Interface Reset Successful", success_msg)
            
            # Refresh device tables after reset
            if hasattr(self, "devices_tab") and self.devices_tab:
                self.devices_tab.populate_device_table()
                self.devices_tab.update_bgp_table()
                self.devices_tab.update_ospf_table()
                self.devices_tab.update_isis_table()
        else:
            error_msg = f"Failed to reset all {len(targets)} interface(s):\n" + "\n".join(errors)
            QMessageBox.critical(self, "Interface Reset Failed", error_msg)

    def _post_off_window(self, url, payload, timeout):
        """requests.post on a worker thread, so that the window stays usable
        while the server works."""
        from traffic_client.stream_logic import _TrafficPostWorker
        from utils.wait_for_worker import run_and_wait
        worker = _TrafficPostWorker(url, payload, timeout)
        run_and_wait(worker)
        self._keepalive_worker(worker)
        if worker.error is not None:
            raise worker.error
        return worker.response
    
    def get_server_url(self, silent=False):
        """Get the current server URL from selected server or main window."""
        try:
            # Try to get from selected server in tree
            selected_items = self.server_tree.selectedItems()
            if selected_items:
                item = selected_items[0]
                parent_item = item.parent()
                if parent_item:
                    # Port item selected - get server from parent
                    server_item = parent_item
                else:
                    # Server item selected
                    server_item = item
                
                server_address = server_item.text(1)  # Server address column
                if server_address and server_address.startswith(("http://", "https://")):
                    return server_address
            
            # Fall back to main window server URL
            if hasattr(self, "main_window") and hasattr(self.main_window, "server_url"):
                return self.main_window.server_url
            
            # Fall back to first selected server
            if hasattr(self, "selected_servers") and self.selected_servers:
                return self.selected_servers[0].get("address")
            
            if not silent:
                QMessageBox.warning(self, "No Server", "No server is available. Please select a server first.")
            return None
        except Exception as e:
            if not silent:
                QMessageBox.warning(self, "Error", f"Failed to get server URL: {e}")
            return None
    
    def readd_ports_dialog(self):
        """Display a dialog to re-add removed ports with checkboxes."""
        dialog = QDialog(self)
        dialog.setWindowTitle("Re-add Ports")
        dialog.setGeometry(300, 300, 400, 400)

        layout = QVBoxLayout(dialog)

        # Tree widget to display available ports grouped by TG with checkboxes
        tree_widget = QTreeWidget()
        tree_widget.setColumnCount(2)
        tree_widget.setHeaderLabels(["TG ID", "Port Name"])
        layout.addWidget(tree_widget)

        # Populate the tree widget with removed ports grouped by TG
        tg_ports_map = {}
        for port in sorted(self.removed_interfaces):  # Sort ports for better grouping
            if " - " in port:
                tg_id, port_name = port.split(" - ", 1)
                tg_ports_map.setdefault(tg_id, []).append(port_name)

        for tg_id, ports in tg_ports_map.items():
            tg_item = QTreeWidgetItem([tg_id, ""])
            tg_item.setFlags(tg_item.flags() & ~Qt.ItemIsSelectable)  # Make TG ID unselectable
            tree_widget.addTopLevelItem(tg_item)
            for port_name in ports:
                port_item = QTreeWidgetItem(["", port_name])
                port_item.setFlags(port_item.flags() | Qt.ItemIsUserCheckable)  # Enable checkbox
                port_item.setCheckState(0, Qt.Unchecked)
                tg_item.addChild(port_item)

        # Confirm and Cancel buttons
        button_layout = QHBoxLayout()
        confirm_button = QPushButton("Re-add Selected Ports")
        confirm_button.clicked.connect(lambda: self.readd_ports_from_tree(tree_widget, dialog))
        button_layout.addWidget(confirm_button)

        cancel_button = QPushButton("Cancel")
        cancel_button.clicked.connect(dialog.reject)
        button_layout.addWidget(cancel_button)

        layout.addLayout(button_layout)
        dialog.exec()
    def readd_ports_from_tree(self, tree_widget, dialog):
        """Re-add selected ports based on checkboxes in the tree widget."""
        selected_ports = []

        # Iterate through the tree widget to find checked items
        for i in range(tree_widget.topLevelItemCount()):
            tg_item = tree_widget.topLevelItem(i)
            for j in range(tg_item.childCount()):
                port_item = tg_item.child(j)
                if port_item.checkState(0) == Qt.Checked:  # Check if the port is selected
                    tg_id = tg_item.text(0)
                    port_name = port_item.text(1)
                    selected_ports.append(f"{tg_id} - {port_name}")

        # Re-add the selected ports
        for port in selected_ports:
            if port in self.removed_interfaces:
                self.removed_interfaces.remove(port)

        # Update the server tree and close the dialog
        self.update_server_tree()
        dialog.accept()
    def readd_ports(self, list_widget, dialog):
        """Re-add the selected ports from the dialog."""
        readded_ports = []
        for i in range(list_widget.count()):
            item = list_widget.item(i)
            if item.checkState() == Qt.Checked:
                port = item.text().strip()
                if " - " in port:  # Ensure correct format
                    tg_id, port_name = port.split(" - ", 1)

                    # Ensure TG ID is properly matched
                    tg_item = None
                    for j in range(self.server_tree.topLevelItemCount()):
                        top_item = self.server_tree.topLevelItem(j)
                        if top_item.text(0) == tg_id:
                            tg_item = top_item
                            break

                    if tg_item:
                        # Avoid duplicates within the TG
                        existing_ports = [tg_item.child(k).text(0) for k in range(tg_item.childCount())]
                        # Check if port_name exists (no bullet prefix needed with icons)
                        if port_name not in existing_ports:
                            port_item = QTreeWidgetItem([port_name, ""])
                            # Set status icon (icon-based, consistent with Streams table)
                            status_icon = QIcon(r_icon("icons/green_dot.png"))
                            # Scale icon to smaller size (12x12)
                            icon_pixmap = status_icon.pixmap(12, 12)
                            scaled_icon = QIcon(icon_pixmap)
                            port_item.setIcon(0, scaled_icon)
                            port_item.setToolTip(0, f"{port_name} - Up")
                            tg_item.addChild(port_item)
                            readded_ports.append(port)
                            # Remove from removed_interfaces
                            self.removed_interfaces.discard(port)

        if readded_ports:
            logger.info(f"Re-added ports: {readded_ports}")
            # Session save removed - only save on explicit user action (Save Session menu or Apply button)
            #QMessageBox.information(self, "Ports Re-added", f"Re-added ports: {', '.join(readded_ports)}")
        else:
            QMessageBox.information(self, "No Ports Selected", "No ports were selected to re-add.")

        dialog.accept()
    def on_server_checkbox_state_changed(self, address, state):
        """Handle state changes for the server selection checkboxes."""
        # Not by row: that changes when a server is removed.
        server = next((s for s in self.server_interfaces
                       if s.get("address") == address), None)
        if server is None:
            return
        if state == Qt.Checked:
            if server not in self.selected_servers:
                self.selected_servers.append(server)
                self.server_url = server["address"]  # ✅ Set it here!
                logger.info(f"Server selected: {server['address']}")
        else:
            if server in self.selected_servers:
                self.selected_servers.remove(server)
                logger.info(f"Server deselected: {server['address']}")
                if self.selected_servers:
                    self.server_url = self.selected_servers[0]["address"]
                else:
                    self.server_url = None  # Reset if no server is selected

        # Update statistics when selection changes (non-blocking)
        from PyQt5.QtCore import QTimer
        def delayed_statistics_update():
            self.fetch_and_update_statistics()
        QTimer.singleShot(100, delayed_statistics_update)  # Small delay to prevent UI blocking
        self._refresh_one_server_tabs()
        self._apply_stream_table_filter()
    def mark_server_offline(self, server, reason="unknown"):
        """Mark a server as offline and update UI/status tracking."""
        server["online"] = False
        logger.error(f"{reason} for {server['address']}")
        self.update_server_status_icon(server, False)
        if server not in self.failed_servers:
            self.failed_servers.append(server)
        if hasattr(self, 'make_server_online_action'):
            self.make_server_online_action.setEnabled(True)