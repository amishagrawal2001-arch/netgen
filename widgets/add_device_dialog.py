from PyQt5.QtWidgets import (
    QDialog,
    QVBoxLayout,
    QGridLayout,
    QHBoxLayout,
    QLineEdit,
    QCheckBox,
    QSpinBox,
    QGroupBox,
    QDialogButtonBox,
    QWidget,
    QFrame,
    QMessageBox,
    QLabel,
    QComboBox,
    QScrollArea,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
)
from PyQt5.QtGui import QIntValidator, QPalette, QRegExpValidator
from PyQt5.QtCore import QRegExp, Qt, QTimer
import re
import uuid
import ipaddress

from utils.address_increment import (
    can_be_an_address, increment_ipv4, increment_ipv6, increment_mac, is_multicast_mac,
    numbered_name)
from widgets.port_picker import PortField

HINT_STYLE = "color: #6b7280; font-size: 11px;"
WARNING_STYLE = "color: #b45309;"


class _FamilyTick(QCheckBox):
    """IPv4 or IPv6 of a protocol. It keeps what was chosen, and shows it
    while the device has that family."""

    def __init__(self, text, tip):
        super().__init__(text)
        self._tip = tip
        self.available = True
        self.kept = False       # see keep_families_without_address
        self.clicked.connect(self._on_clicked)
        self.setChecked(True)

    def _on_clicked(self, on):
        self.chosen = on

    def setChecked(self, on):
        self.chosen = bool(on)
        super().setChecked(self.chosen and self.available)

    def set_available(self, available, way_out):
        self.available = available
        self.kept = self.kept and not available
        self.setEnabled(available)
        self.setToolTip(self._tip if available else way_out)
        super().setChecked(self.chosen and available)

    def is_on(self):
        return self.isChecked() or self.kept


class AddDeviceDialog(QDialog):
    def __init__(self, parent=None, default_iface="", mode="add",
                 existing_devices=None, exclude_device_id=None, ports=None):
        """AddDeviceDialog also serves as the Edit dialog (same form,
        same fields). `mode` controls user-facing labels:

          mode="add"  → "Add New Device" title, "Add Device" button
          mode="edit" → "Edit Device" title, "Update Device" button

        Behavior is identical otherwise; the caller is responsible
        for pre-filling fields when editing.

        `existing_devices` (optional) is a list of device dicts from
        the server (usually the caller's cached device list). When
        provided in "add" mode, the loopback IPv4/IPv6 fields seed to
        the next-available value instead of the static default, so
        the user doesn't accidentally reuse device1's loopback for
        device2 and break OSPF adjacency. In both modes, validate_
        and_accept refuses to submit a collision. `exclude_device_id`
        is the device_id to skip during collision detection (self on
        edit — otherwise the dialog would flag the value being edited
        as a collision with itself).
        `ports` (a widgets.port_picker.Ports) is what the list of the
        Port field offers. Without it the port can only be typed.
        """
        super().__init__(parent)
        self.mode = (mode or "add").lower()
        # Kept for validate_and_accept and pre-fill helpers.
        self._existing_devices = list(existing_devices or [])
        self._exclude_device_id = exclude_device_id
        self._known_ports = ports
        if self.mode == "edit":
            self.setWindowTitle("Edit Device")
        else:
            self.setWindowTitle("Add New Device")
        # Never larger than the screen: a small laptop would cut the buttons off.
        screen = (parent or self).screen().availableGeometry()
        self.setMinimumSize(800, 500)
        self.resize(min(1020, screen.width() - 40), min(760, screen.height() - 80))

        self.default_iface = default_iface
        self._vxlan_local_default = ""
        self._vxlan_remote_default = ""
        self._vxlan_remote_base = "192.168.250.1"  # Base remote loopback IP for VXLAN
        self._vxlan_bridge_svi_default = "10.0.0.100/24"
        self._vxlan_bridge_svi_last_default = ""

        # Main layout
        self.main_layout = QVBoxLayout()
        self.main_layout.setContentsMargins(10, 10, 10, 10)

        # Create scroll area
        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)

        # Create scroll content widget
        self.scroll_content = QWidget()
        self.scroll_layout = QVBoxLayout(self.scroll_content)
        self.scroll_layout.setSpacing(8)
        self.scroll_layout.setContentsMargins(6, 6, 6, 6)

        # Setup form content
        self.setup_basic_device_form()

        # Set scroll content
        self.scroll_area.setWidget(self.scroll_content)
        self.main_layout.addWidget(self.scroll_area)

        # Add button box. Button label depends on mode: "Add Device"
        # for a new device, "Update Device" when editing an existing
        # one. Cancel is unchanged.
        self.button_box = QDialogButtonBox()
        ok_label = "Update Device" if self.mode == "edit" else "Add Device"
        self.ok_button = self.button_box.addButton(ok_label, QDialogButtonBox.AcceptRole)
        self.cancel_button = self.button_box.addButton("Cancel", QDialogButtonBox.RejectRole)
        # Reads live from whatever is entered so far, so it works
        # before and after the device is saved.
        self.upstream_hint_button = self.button_box.addButton(
            "Upstream Config Hint…", QDialogButtonBox.ActionRole,
        )
        self.upstream_hint_button.setToolTip(
            "Shows what to configure on the router or switch at the other end, "
            "for Juniper, Cisco IOS and Arista."
        )

        self.ok_button.clicked.connect(self.validate_and_accept)
        self.cancel_button.clicked.connect(self.reject)
        self.upstream_hint_button.clicked.connect(self._open_upstream_hint_dialog)

        self.main_layout.addWidget(self.button_box)
        self.setLayout(self.main_layout)
        self._set_tab_order()
        self._on_total_changed()
        (self.device_name_input if self.iface_input.text() else self.iface_input).setFocus()

    def _generate_unique_lab_mac(self) -> str:
        """A random locally administered MAC (`02:XX:XX:XX:XX:XX`) that no
        device in `self._existing_devices` has."""
        import random
        _seen = set()
        for _dev in (self._existing_devices or []):
            _m = str(
                _dev.get("mac_address")
                or _dev.get("MAC Address")
                or _dev.get("mac")
                or ""
            ).strip().lower()
            if _m:
                _seen.add(_m)
        for _ in range(8):
            _bytes = [0x02] + [random.randint(0, 0xFF) for _ in range(5)]
            _mac = ":".join(f"{b:02x}" for b in _bytes)
            if _mac not in _seen:
                return _mac
        return _mac

    # ------------------------------------------------------------ the form

    @staticmethod
    def _grid(parent, pairs=2, margins=(0, 0, 0, 0)):
        """A grid of label and field, `pairs` of them side by side."""
        grid = QGridLayout(parent)
        grid.setContentsMargins(*margins)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(7)
        for pair in range(pairs):
            grid.setColumnStretch(3 * pair + 1, 1)
            if pair:
                grid.setColumnMinimumWidth(3 * pair - 1, 6)     # between the pairs
        return grid

    @staticmethod
    def _put(grid, row, pair, text, field, tip=""):
        """Add one label and its field. Returns the label."""
        label = QLabel(text)
        label.setBuddy(field)
        if tip:
            field.setToolTip(tip)
        label.setToolTip(field.toolTip())
        grid.addWidget(label, row, 3 * pair)
        grid.addWidget(field, row, 3 * pair + 1)
        return label

    @staticmethod
    def _line_edit(text="", example="", validator=None):
        field = QLineEdit(text)
        if example:
            field.setPlaceholderText(f"e.g. {example}")
        if validator:
            field.setValidator(validator)
        return field

    @staticmethod
    def _beside(*widgets):
        """The widgets in one line, from the left."""
        line = QHBoxLayout()
        line.setSpacing(12)
        for widget in widgets:
            line.addWidget(widget)
        line.addStretch()
        return line

    def _section(self, title):
        """The fields of one protocol, under its name."""
        section = QWidget()
        grid = self._grid(section)
        name = QLabel(title)
        font = name.font()
        font.setBold(True)
        name.setFont(font)
        rule = QFrame()
        rule.setFrameShape(QFrame.HLine)
        rule.setForegroundRole(QPalette.Mid)
        head = QHBoxLayout()
        head.setSpacing(8)
        head.setContentsMargins(0, 4, 0, 0)
        head.addWidget(name)
        head.addWidget(rule, 1)
        grid.addLayout(head, 0, 0, 1, 5)
        self._section_grids.append(grid)
        return section, grid

    def _put_families(self, grid, row, ipv4, ipv6):
        """The IPv4 and IPv6 ticks of a protocol, at the right."""
        label = QLabel("Address families")
        label.setBuddy(ipv4)
        grid.addWidget(label, row, 3)
        grid.addLayout(self._beside(ipv4, ipv6), row, 4)

    def _align_sections(self):
        """The same columns in all sections."""
        for column in (0, 3):
            width = max(
                item.widget().sizeHint().width()
                for grid in self._section_grids for row in range(1, grid.rowCount())
                for item in [grid.itemAtPosition(row, column)]
                if item and isinstance(item.widget(), QLabel) and item.widget().buddy())
            for grid in self._section_grids:
                grid.setColumnMinimumWidth(column, width)

    def setup_basic_device_form(self):
        """The whole form, from top to bottom."""
        try:
            from utils.device_templates import list_templates
            self._templates_meta = list_templates()
        except Exception:
            self._templates_meta = []
        if self._templates_meta and self.mode != "edit":
            self._add_template_picker()
        self._add_device_group()
        self._add_address_group()
        self._add_protocol_group()
        self._add_batch_group()
        self.scroll_layout.addStretch()

        self._dhcp_client_locks = False
        self._vxlan_was_on = False
        self._on_protocol_enabled_changed()

    def _add_template_picker(self):
        grid = QGridLayout()
        grid.setContentsMargins(4, 0, 4, 0)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(3)
        grid.setColumnStretch(1, 1)
        self.template_combo = QComboBox()
        self.template_combo.addItem("— Custom (no template) —", "")
        for t in self._templates_meta:
            self.template_combo.addItem(t["title"], t["key"])
        label = QLabel("Template")
        label.setBuddy(self.template_combo)
        grid.addWidget(label, 0, 0)
        grid.addWidget(self.template_combo, 0, 1)

        self._template_summary_label = QLabel(
            "Pick a template to pre-fill the form, then tweak as needed."
        )
        self._template_summary_label.setStyleSheet(HINT_STYLE)
        self._template_summary_label.setWordWrap(True)
        grid.addWidget(self._template_summary_label, 1, 1)

        self.template_combo.currentIndexChanged.connect(self._on_template_changed)
        self.scroll_layout.addLayout(grid)

    def _add_device_group(self):
        group = QGroupBox("Device")
        grid = self._grid(group, 3, (10, 8, 10, 10))
        for column, stretch in ((1, 5), (4, 4), (7, 4)):
            grid.setColumnStretch(column, stretch)

        self.device_name_input = QLineEdit()
        if self.mode != "edit":
            self.device_name_input.setPlaceholderText("device1, device2, … if empty")
        self._put(grid, 0, 0, "Name", self.device_name_input,
                  "Letters, digits, dot, hyphen and underscore, up to 64.")

        tip = ("The server and its port that the device is on." if self.mode == "edit" else
               "The server and its port that the device is on. "
               "With several ports, each gets devices of its own.")
        self.iface_input = PortField(
            self.default_iface, self._known_ports, several=self.mode != "edit", tip=tip)
        self._put(grid, 0, 1, "Port", self.iface_input).setToolTip(tip)

        self.vlan_input = self._line_edit("0", "100", QIntValidator(0, 4094, self))
        self._put(grid, 1, 0, "VLAN", self.vlan_input,
                  "VLAN tag of the device, 0 for untagged. "
                  "Each device on a port needs its own.")

        self.mtu_input = self._line_edit("1500", "1500", QIntValidator(68, 9216, self))
        self._put(grid, 1, 1, "MTU", self.mtu_input,
                  "The largest packet in bytes, from 68 to 9216.")

        # A new device gets its own address: two with the same one on a switch
        # take the traffic from each other. Edit fills in the one it has.
        _default_mac = self._generate_unique_lab_mac() if self.mode == "add" else ""
        # Unicast only: servers and switches drop what comes from a broadcast
        # or multicast address (first byte odd).
        mac_re = QRegExp(
            r"^(?!FF:FF:FF:FF:FF:FF$)"
            r"[0-9A-Fa-f][02468ACEace]"
            r"(:[0-9A-Fa-f]{2}){5}$"
        )
        self.mac_input = self._line_edit(
            _default_mac, "02:00:00:00:00:01", QRegExpValidator(mac_re, self))
        self._put(grid, 1, 2, "MAC address", self.mac_input,
                  "A new device gets a random address that no other device has. "
                  "Type another one if your lab needs it.")

        # One device by default: several are an explicit choice.
        self.increment_count = QSpinBox(self)
        self.increment_count.setRange(1, 10000)
        self.increment_count.setValue(1)
        self._vlan_tick = False         # what this dialog set, not the user
        if self.mode == "edit":
            self.increment_count.hide()
        else:
            self._count_label = self._put(
                grid, 0, 2, "Number of devices", self.increment_count,
                "Adds several devices at once. With several ports, each gets this many. "
                "What counts up from one to the next is shown at the end of this form.")

        self.scroll_layout.addWidget(group)

    def _add_address_group(self):
        group = QGroupBox("Addresses")
        grid = QGridLayout(group)
        grid.setContentsMargins(10, 8, 10, 10)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(5)
        for column, (title, stretch) in enumerate(
                (("", 0), ("Address", 6), ("Prefix", 1), ("Gateway", 6), ("Loopback", 6))):
            grid.setColumnStretch(column, stretch)
            if title:
                head = QLabel(title)
                head.setStyleSheet(HINT_STYLE)
                grid.addWidget(head, 0, column)

        # The next free loopbacks, since two routers with the same one get the
        # same router ID.
        _lb4_default = "192.255.0.1"
        _lb6_default = "2001:ff00::1"
        if self.mode != "edit" and self._existing_devices:
            try:
                from utils.address_collision import (
                    next_available_loopback_ipv4,
                    next_available_loopback_ipv6,
                )
                _lb4_default = next_available_loopback_ipv4(self._existing_devices)
                _lb6_default = next_available_loopback_ipv6(self._existing_devices)
            except Exception:
                pass

        self.ipv4_checkbox = QCheckBox("IPv4")
        self.ipv4_checkbox.setChecked(True)
        self.ipv4_input = self._line_edit("192.168.0.2", "192.168.0.2")
        self.ipv4_mask_input = self._line_edit("24", "24", QIntValidator(0, 32, self))
        self.ipv4_gateway_input = self._line_edit("192.168.0.1", "192.168.0.1")
        self.loopback_ipv4_input = self._line_edit(_lb4_default, "192.255.0.1")

        self.ipv6_checkbox = QCheckBox("IPv6")
        self.ipv6_input = self._line_edit("2001:db8::2", "2001:db8::2")
        self.ipv6_mask_input = self._line_edit("64", "64", QIntValidator(0, 128, self))
        self.ipv6_gateway_input = self._line_edit("2001:db8::1", "2001:db8::1")
        self.loopback_ipv6_input = self._line_edit(_lb6_default, "2001:ff00::1")

        for row, (name, *widgets) in enumerate((
            ("IPv4", self.ipv4_checkbox, self.ipv4_input, self.ipv4_mask_input,
             self.ipv4_gateway_input, self.loopback_ipv4_input),
            ("IPv6", self.ipv6_checkbox, self.ipv6_input, self.ipv6_mask_input,
             self.ipv6_gateway_input, self.loopback_ipv6_input),
        ), 1):
            for column, (widget, what, tip) in enumerate(zip(
                widgets,
                ("", "address", "prefix", "gateway", "loopback"),
                (f"Gives the device an {name} address.",
                 f"The {name} address of the device on its port.",
                 "The length of the network part.",
                 "The next router, in the same subnet. BGP takes it as its "
                 "neighbor unless it uses the loopbacks.",
                 "An address of the device itself, not of its port. Routing protocols "
                 "take it as router ID. Each device needs its own."),
            )):
                widget.setToolTip(tip)
                if what:
                    widget.setAccessibleName(f"{name} {what}")
                    widget.setMinimumWidth(
                        widget.fontMetrics().horizontalAdvance("e.g. 64") + 14)
                grid.addWidget(widget, row, column)

        self.ipv4_checkbox.toggled.connect(self._toggle_ip_fields)
        self.ipv6_checkbox.toggled.connect(self._toggle_ip_fields)
        for field in (self.ipv4_input, self.ipv4_gateway_input, self.loopback_ipv4_input):
            field.textChanged.connect(self._refresh_vxlan_defaults_from_ipv4)
        for field in (self.ipv6_input, self.ipv6_mask_input, self.ipv6_gateway_input,
                      self.loopback_ipv6_input):
            field.setEnabled(False)

        self.scroll_layout.addWidget(group)

    def _add_protocol_group(self):
        group = QGroupBox("Protocols")
        layout = QVBoxLayout(group)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(10)

        self.bgp_enable_checkbox = QCheckBox("BGP")
        self.ospf_enable_checkbox = QCheckBox("OSPF")
        self.isis_enable_checkbox = QCheckBox("IS-IS")
        self.dhcp_enable_checkbox = QCheckBox("DHCP")
        self.rocev2_enable_checkbox = QCheckBox("RoCEv2")
        self.vxlan_enable_checkbox = QCheckBox("VXLAN")

        self._section_grids = []
        self._create_protocol_config_widgets()
        self._sections = (
            (self.bgp_enable_checkbox, self.bgp_config_widget),
            (self.ospf_enable_checkbox, self.ospf_config_widget),
            (self.isis_enable_checkbox, self.isis_config_widget),
            (self.dhcp_enable_checkbox, self.dhcp_config_widget),
            (self.rocev2_enable_checkbox, self.rocev2_config_widget),
            (self.vxlan_enable_checkbox, self.vxlan_config_widget),
        )
        ticks = self._beside(*(tick for tick, _ in self._sections))
        ticks.setSpacing(18)
        layout.addLayout(ticks)
        self._align_sections()

        self._scroll_timer = QTimer(self)
        self._scroll_timer.setSingleShot(True)
        self._scroll_timer.timeout.connect(self._show_new_section)
        for tick, section in self._sections:
            section.hide()
            layout.addWidget(section)
            tick.toggled.connect(self._on_protocol_enabled_changed)
            tick.clicked.connect(lambda on, section=section: self._scroll_later(on, section))

        # What the ticks were before the device became a DHCP client
        self._dhcp_prev_ipv4_checked = self.ipv4_checkbox.isChecked()
        self._dhcp_prev_ipv6_checked = self.ipv6_checkbox.isChecked()
        self._dhcp_prev_bgp_checked = self.bgp_enable_checkbox.isChecked()

        self.scroll_layout.addWidget(group)

    def _create_protocol_config_widgets(self):
        """One section with the fields of each protocol."""
        # ---- BGP
        self.bgp_config_widget, grid = self._section("BGP")
        self.bgp_type_combo = QComboBox()
        self.bgp_type_combo.addItem("iBGP (same AS)", "iBGP")
        self.bgp_type_combo.addItem("eBGP (another AS)", "eBGP")
        self._put(grid, 1, 0, "Type", self.bgp_type_combo,
                  "iBGP: both sides have the same AS number. eBGP: they have different ones.")
        self.bgp_toggle_ipv4 = _FamilyTick("IPv4", "BGP with an IPv4 neighbor.")
        self.bgp_toggle_ipv6 = _FamilyTick("IPv6", "BGP with an IPv6 neighbor.")
        self._put_families(grid, 1, self.bgp_toggle_ipv4, self.bgp_toggle_ipv6)

        # AS numbers go up to 4294967295, more than QIntValidator can check.
        self.bgp_local_as_input = self._line_edit(
            "65000", "65000", QRegExpValidator(QRegExp("[0-9]{1,10}"), self))
        self._put(grid, 2, 0, "Local AS", self.bgp_local_as_input,
                  "The AS number of this device, from 1 to 4294967295.")
        self.bgp_remote_as_input = self._line_edit(
            "65000", "65001", QRegExpValidator(QRegExp("[0-9]{1,10}"), self))
        self._put(grid, 2, 1, "Remote AS", self.bgp_remote_as_input,
                  "The AS number of the neighbor. With iBGP it is always the local one.")

        self.bgp_use_loopback_checkbox = QCheckBox("Use loopback")
        self.bgp_use_loopback_checkbox.setToolTip(
            "BGP runs between the loopbacks of both sides, not between the "
            "addresses of the ports.")
        grid.addWidget(self.bgp_use_loopback_checkbox, 3, 1)
        self.bgp_remote_loopback_ip_input = self._line_edit("192.168.250.1", "192.168.250.1")
        self._put(grid, 4, 0, "Remote loopback IPv4", self.bgp_remote_loopback_ip_input,
                  "The IPv4 loopback of the neighbor. Needed when loopbacks are used.")
        self.bgp_remote_loopback_ipv6_input = self._line_edit("2001:ff00:250::1", "2001:ff00:250::1")
        self._put(grid, 4, 1, "Remote loopback IPv6", self.bgp_remote_loopback_ipv6_input,
                  "The IPv6 loopback of the neighbor. Needed when loopbacks are used.")

        self._ebgp_remote_as = ""       # the one typed for eBGP, to come back to
        self.bgp_type_combo.currentIndexChanged.connect(self._on_bgp_type_changed)
        self.bgp_local_as_input.textChanged.connect(self._on_bgp_local_as_changed)
        self.bgp_use_loopback_checkbox.toggled.connect(self._on_bgp_use_loopback_toggled)
        self._on_bgp_type_changed()
        self._on_bgp_use_loopback_toggled(False)

        # ---- OSPF
        self.ospf_config_widget, grid = self._section("OSPF")
        self.ospf_area_id_input = self._line_edit("0.0.0.0", "0.0.0.0")
        self._put(grid, 1, 0, "Area ID", self.ospf_area_id_input,
                  "A number or four numbers with dots. 0 and 0.0.0.0 are both the backbone.")
        self.ospf_toggle_ipv4 = _FamilyTick("IPv4", "OSPFv2, for the IPv4 address.")
        self.ospf_toggle_ipv6 = _FamilyTick("IPv6", "OSPFv3, for the IPv6 address.")
        self._put_families(grid, 1, self.ospf_toggle_ipv4, self.ospf_toggle_ipv6)
        self.ospf_router_id_input = self._line_edit()
        self.ospf_router_id_input.setPlaceholderText("automatic")
        self._put(grid, 2, 0, "Router ID", self.ospf_router_id_input,
                  "Looks like an IPv4 address and is unique in the network. "
                  "Empty: chosen from the addresses of the device.")
        self.ospf_graceful_restart_checkbox = QCheckBox("Graceful restart")
        self.ospf_graceful_restart_checkbox.setToolTip(
            "The neighbors keep the routes of this device while its OSPF restarts.")
        grid.addWidget(self.ospf_graceful_restart_checkbox, 2, 4)
        self.ospf_hello_interval_input = self._line_edit("10", "10")
        self._put(grid, 3, 0, "Hello interval (s)", self.ospf_hello_interval_input,
                  "How often the device says hello. The neighbor needs the same value.")
        self.ospf_dead_interval_input = self._line_edit("40", "40")
        self._put(grid, 3, 1, "Dead interval (s)", self.ospf_dead_interval_input,
                  "Without a hello for this long the neighbor counts as gone. Usually "
                  "four times the hello interval. The neighbor needs the same value.")

        # ---- IS-IS
        self.isis_config_widget, grid = self._section("IS-IS")
        self.isis_area_id_input = self._line_edit("49.0001", "49.0001")
        self._put(grid, 1, 0, "Area ID", self.isis_area_id_input,
                  "The area, such as 49.0001, or a complete NET, such as "
                  "49.0001.0000.0000.0001.00.")
        self.isis_toggle_ipv4 = _FamilyTick("IPv4", "IS-IS carries the IPv4 routes.")
        self.isis_toggle_ipv6 = _FamilyTick("IPv6", "IS-IS carries the IPv6 routes.")
        self._put_families(grid, 1, self.isis_toggle_ipv4, self.isis_toggle_ipv6)
        self.isis_system_id_input = self._line_edit()
        self.isis_system_id_input.setPlaceholderText("automatic")
        self._put(grid, 2, 0, "System ID", self.isis_system_id_input,
                  "Names the device in the area, such as 1921.6800.1001. Each device needs "
                  "its own. Empty: made from its loopback, IPv4 or MAC address.")
        # Only what the user typed may change a complete NET. (textEdited:
        # not for what Edit fills in.)
        self._isis_system_id_user_edited = False
        self.isis_system_id_auto = False
        self.isis_system_id_input.textEdited.connect(
            self._on_isis_system_id_edited
        )
        self.isis_hello_interval_input = self._line_edit("10", "10")
        self._put(grid, 2, 1, "Hello interval (s)", self.isis_hello_interval_input,
                  "How often the device says hello.")

        # ---- DHCP
        self.dhcp_config_widget, grid = self._section("DHCP")
        self.dhcp_mode_combo = QComboBox()
        self.dhcp_mode_combo.addItems(["Server", "Client"])
        self._put(grid, 1, 0, "Mode", self.dhcp_mode_combo,
                  "Server: the device gives addresses to others. "
                  "Client: it gets its own address from a server.")
        self.dhcp_ipv4_enabled_checkbox = QCheckBox("IPv4")
        self.dhcp_ipv4_enabled_checkbox.setChecked(True)
        self.dhcp_ipv4_enabled_checkbox.setToolTip("DHCP for IPv4 addresses.")
        self.dhcp_ipv6_enabled_checkbox = QCheckBox("IPv6")
        self.dhcp_ipv6_enabled_checkbox.setToolTip("DHCPv6, for IPv6 addresses.")
        self._put_families(grid, 1, self.dhcp_ipv4_enabled_checkbox, self.dhcp_ipv6_enabled_checkbox)

        self._dhcp_client_hint = QLabel(
            "A DHCP client gets its addresses from the server, so it has none of its own here.")
        self._dhcp_client_hint.setStyleSheet(HINT_STYLE)
        self._dhcp_client_hint.setWordWrap(True)
        grid.addWidget(self._dhcp_client_hint, 2, 0, 1, 5)

        # The pool is in 172.16.30.0/24, not in the 192.168.0.0/24 of the other
        # devices, so that it is plain which of the two is the DHCP subnet.
        self.dhcp_ipv4_container = QWidget()
        pool = self._grid(self.dhcp_ipv4_container)
        self._section_grids.append(pool)
        self.dhcp_pool_start_input = self._line_edit("172.16.30.10", "172.16.30.10")
        self._put(pool, 1, 0, "Pool start", self.dhcp_pool_start_input,
                  "The first address for the clients.")
        self.dhcp_pool_end_input = self._line_edit("172.16.30.200", "172.16.30.200")
        self._put(pool, 1, 1, "Pool end", self.dhcp_pool_end_input,
                  "The last address for the clients.")
        self.dhcp_lease_time_input = self._line_edit("3600", "3600")
        self._put(pool, 2, 0, "Lease time (s)", self.dhcp_lease_time_input,
                  "How long a client may keep its address, at least 60 seconds.")
        self.dhcp_gateway_route_input = self._line_edit("172.16.30.0/24", "172.16.30.0/24")
        self._put(pool, 2, 1, "Gateway route", self.dhcp_gateway_route_input,
                  "The network that the device reaches through its gateway or the relay, "
                  "usually the one of the pool. Empty: no such route.")
        self.dhcp_relay_return_hop_input = self._line_edit("", "172.16.30.1")
        self._put(pool, 3, 0, "Relay return hop", self.dhcp_relay_return_hop_input,
                  "For clients in another network, whose requests come through a relay agent "
                  "(a switch or router): its address in the network of this server. The "
                  "answers go back through it. Empty for direct-attached clients.")
        self.dhcp_pool_router_input = self._line_edit("", "192.0.2.1")
        self._put(pool, 3, 1, "Pool router", self.dhcp_pool_router_input,
                  "The gateway that the clients are told to use. It has to be in the client "
                  "subnet. Empty: the IPv4 gateway of this device, which fits when the "
                  "clients are in the same network.")
        grid.addWidget(self.dhcp_ipv4_container, 3, 0, 1, 5)

        self.dhcp_ipv6_container = QWidget()
        pool = self._grid(self.dhcp_ipv6_container)
        self._section_grids.append(pool)
        self.dhcp6_pool_start_input = self._line_edit("2001:db8::100", "2001:db8::100")
        self._put(pool, 1, 0, "IPv6 pool start", self.dhcp6_pool_start_input,
                  "The first IPv6 address for the clients.")
        self.dhcp6_pool_end_input = self._line_edit("2001:db8::1ff", "2001:db8::1ff")
        self._put(pool, 1, 1, "IPv6 pool end", self.dhcp6_pool_end_input,
                  "The last IPv6 address for the clients.")
        self.dhcp6_lease_time_input = self._line_edit("3600", "3600")
        self._put(pool, 2, 0, "IPv6 lease time (s)", self.dhcp6_lease_time_input,
                  "How long a client may keep its IPv6 address.")
        self.dhcp6_prefix_input = self._line_edit("64", "64")
        self._put(pool, 2, 1, "IPv6 prefix", self.dhcp6_prefix_input,
                  "The length of the network part of the pool, usually 64.")
        self.dhcp6_server_ip_input = self._line_edit("2001:db8::1", "2001:db8::1")
        self._put(pool, 3, 0, "Server IPv6 address", self.dhcp6_server_ip_input,
                  "The address of this server in the network of the pool. "
                  "Empty: one is taken from there.")
        self.dhcp6_gateway_input = self._line_edit("", "2001:db8::1")
        self._put(pool, 3, 1, "IPv6 gateway", self.dhcp6_gateway_input,
                  "The next router for the IPv6 routes. May be empty.")
        self.dhcp6_gateway_route_input = self._line_edit("", "2001:db8:1::/64")
        self._put(pool, 4, 0, "IPv6 routes", self.dhcp6_gateway_route_input,
                  "Networks that the device reaches through the IPv6 gateway, with commas "
                  "between them. May be empty.")
        grid.addWidget(self.dhcp_ipv6_container, 4, 0, 1, 5)
        # Without a title over all columns, Qt leaves out the spacing beside
        # the empty one between the pairs.
        for container in (self.dhcp_ipv4_container, self.dhcp_ipv6_container):
            container.layout().setColumnMinimumWidth(2, 14)

        self.dhcp_mode_combo.currentTextChanged.connect(self._on_dhcp_mode_changed)
        self.dhcp_ipv4_enabled_checkbox.toggled.connect(self._update_dhcp_field_states)
        self.dhcp_ipv6_enabled_checkbox.toggled.connect(self._update_dhcp_field_states)

        # ---- RoCEv2
        self.rocev2_config_widget, grid = self._section("RoCEv2")
        only_hint = "Used in Upstream Config Hint, for the settings of the switch."
        self.rocev2_priority_input = self._line_edit("0", "3")
        self._put(grid, 1, 0, "Priority", self.rocev2_priority_input,
                  f"The traffic class without loss (PFC), from 0 to 7. {only_hint}")
        self.rocev2_dscp_input = self._line_edit("46", "46")
        self._put(grid, 1, 1, "DSCP", self.rocev2_dscp_input,
                  f"The mark in the IP header of the packets, from 0 to 63. {only_hint}")
        self.rocev2_udp_port_input = self._line_edit("4791", "4791")
        self._put(grid, 2, 0, "UDP port", self.rocev2_udp_port_input,
                  f"RoCEv2 normally uses 4791. {only_hint}")

        # ---- VXLAN
        self.vxlan_config_widget, grid = self._section("VXLAN")
        self.vxlan_vni_input = self._line_edit("5000", "5000", QIntValidator(1, 16777215, self))
        self._put(grid, 1, 0, "VNI", self.vxlan_vni_input,
                  "The number of the VXLAN network, from 1 to 16777215. "
                  "Both ends of the tunnel need the same.")
        self.vxlan_udp_port_input = self._line_edit("4789", "4789", QIntValidator(1, 65535, self))
        self._put(grid, 1, 1, "UDP port", self.vxlan_udp_port_input,
                  "VXLAN normally uses 4789. Both ends need the same.")
        self.vxlan_local_ip_input = self._line_edit("", "192.255.0.1")
        self._put(grid, 2, 0, "Local endpoint", self.vxlan_local_ip_input,
                  "This device's end of the tunnel (VTEP), usually its loopback.")
        self.vxlan_remote_input = self._line_edit("", "192.168.250.1")
        self._put(grid, 2, 1, "Remote endpoints", self.vxlan_remote_input,
                  "The other ends of the tunnel (VTEPs), with commas between them.")
        self.vxlan_bridge_svi_ip_input = self._line_edit("", "10.0.0.100/24")
        self._put(grid, 3, 0, "Bridge SVI address", self.vxlan_bridge_svi_ip_input,
                  "The address of the device inside the VXLAN network, with its prefix. "
                  "May be empty.")
        self.vxlan_vlan_id_input = self._line_edit("", "100", QIntValidator(1, 4094, self))
        self._put(grid, 3, 1, "VLAN for this VNI", self.vxlan_vlan_id_input,
                  "The VLAN that this VNI carries, from 1 to 4094. May be empty.")

    # ------------------------------------------------------ several devices

    def _add_batch_group(self):
        """What counts up when several devices are added, and the result."""
        self.batch_group = QGroupBox("Several devices")
        layout = QVBoxLayout(self.batch_group)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(8)

        self.increment_enable_all = QCheckBox("All")
        self.increment_enable_all.setToolTip("Tick or untick all of these.")
        hint = QLabel("Ticked: counts up from one device to the next, at the position beside it.")
        hint.setStyleSheet(HINT_STYLE)
        layout.addLayout(self._beside(self.increment_enable_all, hint))

        # MAC, IPv4, IPv6 and Loopback are ticked from the start: devices that
        # share one disturb each other. VLAN: see _on_count_changed. Gateway:
        # see _tick_gateway_if_needed. VXLAN: _batch_problem asks for it.
        self.increment_checkbox_vlan = QCheckBox("VLAN")
        self.increment_checkbox_mac = QCheckBox("MAC address")
        self.increment_checkbox_mac.setChecked(True)
        self.increment_checkbox_ipv4 = QCheckBox("IPv4 address")
        self.increment_checkbox_ipv4.setChecked(True)
        self.increment_checkbox_gateway = QCheckBox("Gateway")
        self.increment_checkbox_ipv6 = QCheckBox("IPv6 address")
        self.increment_checkbox_ipv6.setChecked(True)
        self.increment_checkbox_loopback = QCheckBox("Loopback")
        self.increment_checkbox_loopback.setChecked(True)
        self.increment_checkbox_vxlan = QCheckBox("VXLAN")

        def positions(names, start, tip, before=""):
            combo = QComboBox()
            combo.addItems([before + name for name in names])
            combo.setCurrentIndex(start)
            combo.setToolTip(tip)
            return combo

        # From the right, as the functions in utils/address_increment count.
        numbers = [f"{n} number" for n in ("4th", "3rd", "2nd", "1st")]
        groups = [f"{n} group" for n in ("8th", "7th", "6th", "5th", "4th", "3rd", "2nd", "1st")]
        in_bytes = [f"{n} byte" for n in ("6th", "5th", "4th", "3rd", "2nd", "1st")]

        # The 3rd number or group is the subnet: each device gets its own, as
        # its own VLAN needs it.
        vlan_step = QLabel("+1")
        self.mac_byte_combo = positions(
            in_bytes, 0, "Which byte counts up. The first three name the vendor.")
        self.ipv4_octet_combo = positions(
            numbers, 1, "Which number counts up: with the 3rd, 192.168.0.2 is followed by 192.168.1.2.")
        self.gateway_octet_combo = positions(
            numbers, 1, "Which number of the IPv4 gateway counts up. "
            "The IPv6 gateway counts where the IPv6 address does.")
        self.ipv6_hextet_combo = positions(
            groups, 5, "Which group counts up: with the 3rd, 2001:db8::2 is followed by 2001:db8:1::2.")
        self.loopback_ipv4_octet_combo = positions(
            numbers, 1, "Which number of the IPv4 loopback counts up.", "IPv4: ")
        self.loopback_ipv6_hextet_combo = positions(
            groups, 5, "Which group of the IPv6 loopback counts up.", "IPv6: ")
        self.vxlan_vni_increment_combo = positions(
            ("+1", "+10", "+100", "+1000"), 0, "How far the VNI is from one device to the next.", "VNI ")
        self.vxlan_local_octet_combo = positions(
            numbers, 1, "Which number of the local endpoint counts up.", "Local: ")
        self.vxlan_remote_octet_combo = positions(
            numbers, 1, "Which number of the remote endpoints counts up.", "Remote: ")
        self.vxlan_udp_increment_combo = positions(
            ("+0", "+1", "+10", "+100"), 0, "How far the UDP port is from one device to the next. "
            "+0: the same for all, as other VXLAN devices expect it.", "UDP port ")
        self._gateway_as_ipv6 = QLabel("as the IPv6 address")

        # Each tick with what is beside it
        self._batch_items = (
            (self.increment_checkbox_vlan, (vlan_step,)),
            (self.increment_checkbox_mac, (self.mac_byte_combo,)),
            (self.increment_checkbox_ipv4, (self.ipv4_octet_combo,)),
            (self.increment_checkbox_gateway, (self.gateway_octet_combo, self._gateway_as_ipv6)),
            (self.increment_checkbox_ipv6, (self.ipv6_hextet_combo,)),
            (self.increment_checkbox_loopback,
             (self.loopback_ipv4_octet_combo, self.loopback_ipv6_hextet_combo)),
            (self.increment_checkbox_vxlan,
             (self.vxlan_vni_increment_combo, self.vxlan_udp_increment_combo,
              self.vxlan_local_octet_combo, self.vxlan_remote_octet_combo)),
        )
        self._batch_grid = QGridLayout()
        self._batch_grid.setHorizontalSpacing(8)
        self._batch_grid.setVerticalSpacing(5)
        self._batch_grid.setColumnMinimumWidth(2, 24)
        self._batch_grid.setColumnStretch(4, 1)
        self._batch_cells = []
        self._batch_shown = None
        for tick, beside in self._batch_items:
            tick.setParent(self.batch_group)
            tick.setFixedHeight(self.mac_byte_combo.sizeHint().height())
            # Two in a line: the four of VXLAN are too wide for a small window.
            cell = QWidget(self.batch_group)
            lines = QGridLayout(cell)
            lines.setContentsMargins(0, 0, 0, 0)
            lines.setHorizontalSpacing(8)
            lines.setVerticalSpacing(5)
            lines.setColumnStretch(2, 1)
            for i, widget in enumerate(beside):
                lines.addWidget(widget, i // 2, i % 2)
            self._batch_cells.append(cell)
        layout.addLayout(self._batch_grid)

        # The result, or in its place why these devices cannot be added
        self.batch_preview = QTableWidget()
        self.batch_preview.setEditTriggers(QTableWidget.NoEditTriggers)
        self.batch_preview.setSelectionMode(QTableWidget.NoSelection)
        self.batch_preview.setFocusPolicy(Qt.NoFocus)
        self.batch_preview.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.batch_preview.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.batch_preview.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.batch_preview.horizontalHeader().setSectionsClickable(False)
        self.batch_preview.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
        self.batch_preview.verticalHeader().setSectionsClickable(False)
        self.batch_preview.verticalHeader().setMinimumSectionSize(16)
        self.batch_preview.verticalHeader().setDefaultSectionSize(
            self.fontMetrics().height() + 5)
        self.batch_problem_label = QLabel()
        self.batch_problem_label.setStyleSheet(WARNING_STYLE)
        self.batch_problem_label.setWordWrap(True)
        self.batch_problem_label.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self._batch_result = QStackedWidget()
        self._batch_result.addWidget(self.batch_preview)
        self._batch_result.addWidget(self.batch_problem_label)
        layout.addWidget(self._batch_result)

        self._problem_timer = QTimer(self)
        self._problem_timer.setSingleShot(True)
        self._problem_timer.setInterval(300)
        self._problem_timer.timeout.connect(self._show_batch_problem)

        self.increment_enable_all.toggled.connect(self._on_enable_all_toggled)
        self.increment_count.valueChanged.connect(self._on_count_changed)
        self.iface_input.textChanged.connect(self._on_total_changed)
        self._gateway_tick = False      # what this dialog set, not the user
        for changed in (
            self.increment_count.valueChanged,
            self.ipv4_octet_combo.currentIndexChanged, self.ipv6_hextet_combo.currentIndexChanged,
            self.increment_checkbox_ipv4.toggled, self.increment_checkbox_ipv6.toggled,
            self.ipv4_checkbox.toggled, self.ipv6_checkbox.toggled,
            self.ipv4_input.textChanged, self.ipv6_input.textChanged,
            self.ipv4_mask_input.textChanged, self.ipv6_mask_input.textChanged,
            self.ipv4_gateway_input.textChanged, self.ipv6_gateway_input.textChanged,
        ):
            changed.connect(self._tick_gateway_if_needed)

        for tick, _ in self._batch_items:
            tick.toggled.connect(self._on_individual_checkbox_toggled)
        for field in (
            self.device_name_input, self.vlan_input, self.mac_input,
            self.ipv4_input, self.ipv4_mask_input, self.ipv4_gateway_input, self.loopback_ipv4_input,
            self.ipv6_input, self.ipv6_mask_input, self.ipv6_gateway_input, self.loopback_ipv6_input,
            self.vxlan_vni_input, self.vxlan_udp_port_input, self.vxlan_local_ip_input,
            self.vxlan_remote_input,
        ):
            field.textChanged.connect(self._refresh_batch)
        for _, beside in self._batch_items:
            for combo in beside:
                if isinstance(combo, QComboBox):
                    combo.currentIndexChanged.connect(self._refresh_batch)

        self.batch_group.hide()
        self.scroll_layout.addWidget(self.batch_group)

    def _set_tab_order(self):
        """The Tab key goes through the form as the eye does."""
        batch = [widget for tick, beside in self._batch_items
                 for widget in (tick, *beside) if not isinstance(widget, QLabel)]
        # Each system has its own order of the buttons.
        line = self.button_box.layout()
        buttons = [line.itemAt(i).widget() for i in range(line.count()) if line.itemAt(i).widget()]
        chain = [
            *([self.template_combo] if hasattr(self, "template_combo") else []),
            self.device_name_input, self.iface_input,
            *([self.increment_count] if self.mode != "edit" else []),
            self.vlan_input, self.mtu_input, self.mac_input,
            self.ipv4_checkbox, self.ipv4_input, self.ipv4_mask_input,
            self.ipv4_gateway_input, self.loopback_ipv4_input,
            self.ipv6_checkbox, self.ipv6_input, self.ipv6_mask_input,
            self.ipv6_gateway_input, self.loopback_ipv6_input,
            *(tick for tick, _ in self._sections),
            self.bgp_type_combo, self.bgp_toggle_ipv4, self.bgp_toggle_ipv6,
            self.bgp_local_as_input, self.bgp_remote_as_input, self.bgp_use_loopback_checkbox,
            self.bgp_remote_loopback_ip_input, self.bgp_remote_loopback_ipv6_input,
            self.ospf_area_id_input, self.ospf_toggle_ipv4, self.ospf_toggle_ipv6,
            self.ospf_router_id_input, self.ospf_graceful_restart_checkbox,
            self.ospf_hello_interval_input, self.ospf_dead_interval_input,
            self.isis_area_id_input, self.isis_toggle_ipv4, self.isis_toggle_ipv6,
            self.isis_system_id_input, self.isis_hello_interval_input,
            self.dhcp_mode_combo, self.dhcp_ipv4_enabled_checkbox, self.dhcp_ipv6_enabled_checkbox,
            self.dhcp_pool_start_input, self.dhcp_pool_end_input,
            self.dhcp_lease_time_input, self.dhcp_gateway_route_input,
            self.dhcp_relay_return_hop_input, self.dhcp_pool_router_input,
            self.dhcp6_pool_start_input, self.dhcp6_pool_end_input,
            self.dhcp6_lease_time_input, self.dhcp6_prefix_input,
            self.dhcp6_server_ip_input, self.dhcp6_gateway_input, self.dhcp6_gateway_route_input,
            self.rocev2_priority_input, self.rocev2_dscp_input, self.rocev2_udp_port_input,
            self.vxlan_vni_input, self.vxlan_udp_port_input,
            self.vxlan_local_ip_input, self.vxlan_remote_input,
            self.vxlan_bridge_svi_ip_input, self.vxlan_vlan_id_input,
            self.increment_enable_all, *batch,
            self.scroll_area,           # here the arrow keys scroll down to the preview
            *buttons,
        ]
        for one, following in zip(chain, chain[1:]):
            self.setTabOrder(one, following)

    # ------------------------------------------------------- what is shown

    def _on_template_changed(self, idx: int):
        """Apply the selected template's defaults to the form.

        Updates the summary line and walks the template registry to
        push each field into the matching widget. The 'Custom' option
        is a sentinel — it leaves the form alone for from-scratch
        entry.
        """
        key = self.template_combo.itemData(idx)
        if not key:
            self._template_summary_label.setText(
                "Pick a template to pre-fill the form, then tweak as needed."
            )
            return
        # Find the summary text from the metadata cache.
        meta = next((t for t in self._templates_meta if t["key"] == key), None)
        if meta:
            self._template_summary_label.setText(meta["summary"])
        try:
            from utils.device_templates import apply_to_dialog
            apply_to_dialog(self, key)
        except Exception as exc:
            self._template_summary_label.setText(
                f"Template '{key}' failed to apply: {exc}"
            )

    def _on_protocol_enabled_changed(self, _on=None):
        """Show the section of each ticked protocol."""
        for tick, section in self._sections:
            section.setVisible(tick.isChecked())
        self._on_dhcp_mode_changed()

        vxlan = self.vxlan_enable_checkbox.isChecked()
        if vxlan and not self._vxlan_was_on:
            self._refresh_vxlan_defaults_from_ipv4()
            self._apply_default_vxlan_bridge_svi()
        self._vxlan_was_on = vxlan
        self._refresh_batch()

    def _scroll_later(self, on, section):
        """Once the section that was just ticked has its place"""
        self._new_section = section if on else None
        self._scroll_timer.start(0)

    def _show_new_section(self):
        if self._new_section and self._new_section.isVisible():
            self._scroll_to(self._new_section)

    def _scroll_to(self, widget):
        """Scroll until the widget is seen, its upper part first."""
        self.scroll_layout.activate()
        top = widget.mapTo(self.scroll_content, widget.rect().topLeft()).y()
        x = widget.mapTo(self.scroll_content, widget.rect().topLeft()).x()
        self.scroll_area.ensureVisible(x, top + widget.height(), 0, 10)
        self.scroll_area.ensureVisible(x, top, 0, 10)

    def _toggle_ip_fields(self):
        """Enable the fields of the ticked address families.

        When a family is ticked, its empty fields get their defaults."""
        ipv4_on = self.ipv4_checkbox.isChecked()
        ipv6_on = self.ipv6_checkbox.isChecked()
        ipv4_new = ipv4_on and not self.ipv4_input.isEnabled()
        ipv6_new = ipv6_on and not self.ipv6_input.isEnabled()

        IPV4_DEFAULTS = {
            self.ipv4_input:         "192.168.0.2",
            self.ipv4_mask_input:    "24",
            self.ipv4_gateway_input: "192.168.0.1",
            self.loopback_ipv4_input: "192.255.0.1",
        }
        IPV6_DEFAULTS = {
            self.ipv6_input:         "2001:db8::2",
            self.ipv6_mask_input:    "64",
            self.ipv6_gateway_input: "2001:db8::1",
            self.loopback_ipv6_input: "2001:ff00::1",
        }
        for family_on, defaults in ((ipv4_on, IPV4_DEFAULTS), (ipv6_on, IPV6_DEFAULTS)):
            for field in defaults:
                field.setEnabled(family_on)
        if self.mode == "edit":
            # A device without a loopback stays without one
            del IPV4_DEFAULTS[self.loopback_ipv4_input]
            del IPV6_DEFAULTS[self.loopback_ipv6_input]
        # Nor does one with an address get a gateway that it did not have
        if self.ipv4_input.text().strip():
            del IPV4_DEFAULTS[self.ipv4_gateway_input]
        if self.ipv6_input.text().strip():
            del IPV6_DEFAULTS[self.ipv6_gateway_input]

        for family_new, defaults in ((ipv4_new, IPV4_DEFAULTS), (ipv6_new, IPV6_DEFAULTS)):
            for field, default in defaults.items():
                if family_new and not field.text().strip():
                    field.setText(default)
        self._update_family_ticks()
        self._refresh_batch()

    # ---------------------------------------------- BGP and address families

    def set_bgp_type(self, bgp_type):
        """'iBGP' or 'eBGP'"""
        self.bgp_type_combo.setCurrentIndex(self.bgp_type_combo.findData(bgp_type))

    def _on_bgp_type_changed(self, _index=None):
        """iBGP: the remote AS is the local one. eBGP: it is another one."""
        ebgp = self.bgp_type_combo.currentData() == "eBGP"
        local_as = self.bgp_local_as_input.text().strip()
        remote_as = self.bgp_remote_as_input.text().strip()
        if not ebgp:
            if remote_as != local_as:
                self._ebgp_remote_as = remote_as
            self.bgp_remote_as_input.setText(local_as)
        elif remote_as == local_as:
            other = self._ebgp_remote_as
            if (not other or other == local_as) and local_as.isdigit():
                other = str(int(local_as) + (1 if int(local_as) < 4294967295 else -1))
            self.bgp_remote_as_input.setText(other)
        self.bgp_remote_as_input.setEnabled(ebgp)

    def _on_bgp_local_as_changed(self, local_as):
        if self.bgp_type_combo.currentData() == "iBGP":
            self.bgp_remote_as_input.setText(local_as.strip())

    def _on_bgp_use_loopback_toggled(self, checked):
        """The remote loopbacks matter only when loopbacks are used."""
        self.bgp_remote_loopback_ip_input.setEnabled(checked)
        self.bgp_remote_loopback_ipv6_input.setEnabled(checked)

    def _is_dhcp_client(self):
        return (self.dhcp_enable_checkbox.isChecked()
                and self.dhcp_mode_combo.currentText().strip().lower() == "client")

    def _device_families(self):
        """Has the device IPv4, has it IPv6? A DHCP client has what it asks for."""
        ticks = ((self.dhcp_ipv4_enabled_checkbox, self.dhcp_ipv6_enabled_checkbox)
                 if self._is_dhcp_client() else (self.ipv4_checkbox, self.ipv6_checkbox))
        return tuple(tick.isChecked() for tick in ticks)

    def _update_family_ticks(self):
        """BGP, OSPF and IS-IS can only run on what the device has."""
        place = "under DHCP" if self._is_dhcp_client() else "under Addresses"
        for ip, available in zip(("ipv4", "ipv6"), self._device_families()):
            for protocol in ("bgp", "ospf", "isis"):
                tick = getattr(self, f"{protocol}_toggle_{ip}")
                tick.set_available(available, f"The device has no {tick.text()} address. "
                                              f"Tick {tick.text()} {place} first.")

    def keep_families_without_address(self):
        """For Edit, once the fields are filled in. A device can have BGP or
        OSPF for a family it has no address of. As long as the user leaves the
        family off, an edit of something else must not take that away."""
        for protocol in ("bgp", "ospf"):
            for ip in ("ipv4", "ipv6"):
                tick = getattr(self, f"{protocol}_toggle_{ip}")
                tick.kept = tick.chosen and not tick.available

    def _on_isis_system_id_edited(self, _text=""):
        self._isis_system_id_user_edited = True

    # --------------------------------------------------------------- DHCP

    def _update_dhcp_field_states(self, _on=None):
        """Show the fields of the mode and the address families of DHCP."""
        client = self.dhcp_mode_combo.currentText().strip().lower() == "client"
        ipv4_active = not client and self.dhcp_ipv4_enabled_checkbox.isChecked()
        ipv6_active = not client and self.dhcp_ipv6_enabled_checkbox.isChecked()

        # Populate sensible defaults when enabling IPv6 DHCP for the first time
        if ipv6_active:
            if not self.dhcp6_pool_start_input.text().strip():
                self.dhcp6_pool_start_input.setText("2001:db8::100")
            if not self.dhcp6_pool_end_input.text().strip():
                self.dhcp6_pool_end_input.setText("2001:db8::1ff")
            if not self.dhcp6_prefix_input.text().strip():
                self.dhcp6_prefix_input.setText("64")
            if not self.dhcp6_server_ip_input.text().strip():
                self.dhcp6_server_ip_input.setText("2001:db8::1")
            if not self.dhcp6_lease_time_input.text().strip():
                self.dhcp6_lease_time_input.setText("3600")

        self._dhcp_client_hint.setVisible(client)
        self.dhcp_ipv4_container.setVisible(ipv4_active)
        self.dhcp_ipv6_container.setVisible(ipv6_active)
        self._update_family_ticks()
        self._refresh_batch()

    def _on_dhcp_mode_changed(self, _mode=None):
        """A DHCP client has no addresses of its own, and this form no BGP for
        it. What there was before comes back when it is no client any more."""
        client = self._is_dhcp_client()
        if client != self._dhcp_client_locks:
            self._dhcp_client_locks = client
            if client:
                self._dhcp_prev_ipv4_checked = self.ipv4_checkbox.isChecked()
                self._dhcp_prev_ipv6_checked = self.ipv6_checkbox.isChecked()
                self._dhcp_prev_bgp_checked = self.bgp_enable_checkbox.isChecked()
                self._dhcp_prev_texts = [(field, field.text()) for field in (
                    self.ipv4_input, self.ipv4_mask_input, self.ipv4_gateway_input,
                    self.loopback_ipv4_input, self.ipv6_input, self.ipv6_mask_input,
                    self.ipv6_gateway_input, self.loopback_ipv6_input)]
                self.ipv4_checkbox.setChecked(False)
                self.ipv6_checkbox.setChecked(False)
                self.bgp_enable_checkbox.setChecked(False)
                for field, _ in self._dhcp_prev_texts:
                    field.clear()
            else:
                for field, text in self._dhcp_prev_texts:
                    if not field.text():
                        field.setText(text)
                self.ipv4_checkbox.setChecked(self._dhcp_prev_ipv4_checked)
                self.ipv6_checkbox.setChecked(self._dhcp_prev_ipv6_checked)
                self.bgp_enable_checkbox.setChecked(self._dhcp_prev_bgp_checked)
            for tick in (self.ipv4_checkbox, self.ipv6_checkbox, self.bgp_enable_checkbox):
                tick.setEnabled(not client)

        if (self.dhcp_enable_checkbox.isChecked() and not client
                and self.dhcp_ipv4_enabled_checkbox.isChecked()):
            # The same values as the fields have from the start
            if not self.dhcp_pool_start_input.text().strip():
                self.dhcp_pool_start_input.setText("172.16.30.10")
            if not self.dhcp_pool_end_input.text().strip():
                self.dhcp_pool_end_input.setText("172.16.30.200")
            if not self.dhcp_gateway_route_input.text().strip():
                self.dhcp_gateway_route_input.setText("172.16.30.0/24")
            # Not in Edit: a server without a gateway stays without one.
            if self.mode != "edit" and not self.ipv4_gateway_input.text().strip():
                self.ipv4_gateway_input.setText("172.16.30.1")
        self._update_dhcp_field_states()

    # -------------------------------------------------------------- VXLAN

    def _apply_default_vxlan_bridge_svi(self):
        """The bridge SVI address that a new tunnel gets"""
        current_value = self.vxlan_bridge_svi_ip_input.text().strip()
        if not current_value or current_value == self._vxlan_bridge_svi_last_default:
            self.vxlan_bridge_svi_ip_input.setText(self._vxlan_bridge_svi_default)
            self._vxlan_bridge_svi_last_default = self._vxlan_bridge_svi_default

    def _refresh_vxlan_defaults_from_ipv4(self, _text=None):
        """The local endpoint is the IPv4 loopback and the remote one a default,
        until the user types others."""
        if not self.vxlan_enable_checkbox.isChecked():
            return
        loopback_ipv4 = self.loopback_ipv4_input.text().strip() if self.ipv4_checkbox.isChecked() else ""
        remote_loopback = self._vxlan_remote_base

        current_local = self.vxlan_local_ip_input.text().strip()
        if not current_local or current_local == self._vxlan_local_default:
            self.vxlan_local_ip_input.setText(loopback_ipv4)
            self._vxlan_local_default = loopback_ipv4

        current_remote = self.vxlan_remote_input.text().strip()
        if not current_remote or current_remote == self._vxlan_remote_default:
            self.vxlan_remote_input.setText(remote_loopback)
            self._vxlan_remote_default = remote_loopback

    # ----------------------------------------- several devices: the result

    def chosen_ports(self):
        """"TG 0 - ens1f0" for each port that is to get devices"""
        return self.iface_input.chosen()

    def _total(self):
        """How many devices there will be: the number is for each port."""
        return self.increment_count.value() * max(1, len(self.chosen_ports()))

    def _on_count_changed(self, count):
        """The devices on one port need a VLAN each. One on each of several
        ports does not. What the user unticks after that stays so."""
        tick = self.increment_checkbox_vlan
        if self._vlan_tick == (count == 1) and tick.isChecked() == self._vlan_tick:
            self._vlan_tick = count > 1
            tick.setChecked(count > 1)
        self._on_total_changed()

    def _on_total_changed(self, _=None):
        """There is another number of devices, or there are other ports."""
        if self.mode == "edit":
            return
        total = self._total()
        self._count_label.setText(
            "Devices per port" if len(self.chosen_ports()) > 1 else "Number of devices")
        self.ok_button.setText(f"Add {total} Devices" if total > 1 else "Add Device")
        self.batch_group.setVisible(total > 1)
        self._tick_gateway_if_needed()
        self._refresh_batch()

    def _tick_gateway_if_needed(self):
        """Tick Gateway when the last device is not in the subnet of the first
        gateway, else all share that one. What the user ticked stays so."""
        box = self.increment_checkbox_gateway
        if box.isChecked() != self._gateway_tick:
            return
        last = self._total() - 1
        try:
            needed = last > 0 and any(
                gateway and ipaddress.ip_address(gateway) not in ipaddress.ip_network(
                    f"{increment(address, last * counts, place)}/{mask}", strict=False)
                for _, increment, address, mask, gateway, counts, place in self._fixed_addresses())
        except ValueError:      # half typed
            return
        self._gateway_tick = needed
        box.setChecked(needed)

    def _fixed_addresses(self):
        """What the dialog has for IPv4 and IPv6, where the devices have an
        address of their own. counts, place: how the address counts up."""
        # A DHCP client gets its address and gateway from the server.
        if self._is_dhcp_client():
            return []
        found = []
        for name, increment, any_mask, combo in (
            ("IPv4", increment_ipv4, "24", self.ipv4_octet_combo),
            ("IPv6", increment_ipv6, "64", self.ipv6_hextet_combo),
        ):
            ip = name.lower()
            address, mask, gateway = (
                getattr(self, f"{ip}_{field}").text().strip()
                for field in ("input", "mask_input", "gateway_input"))
            if address and getattr(self, f"{ip}_checkbox").isChecked():
                counts = getattr(self, f"increment_checkbox_{ip}").isChecked()
                found.append((name, increment, address, mask or any_mask, gateway, counts, combo.currentIndex()))
        return found

    def _on_enable_all_toggled(self, checked):
        """Set all ticks alike."""
        for tick, _ in self._batch_items:
            tick.blockSignals(True)
            tick.setChecked(checked)
            tick.blockSignals(False)
        self._refresh_batch()

    def _on_individual_checkbox_toggled(self, _on=None):
        """All is ticked while each tick that is shown is."""
        self.increment_enable_all.blockSignals(True)
        self.increment_enable_all.setChecked(
            all(tick.isChecked() for tick, _ in self._batch_items if not tick.isHidden()))
        self.increment_enable_all.blockSignals(False)
        self._refresh_batch()

    def _place_batch_items(self):
        """Put what this device has into the grid, two in a line."""
        ipv4, ipv6 = self.ipv4_checkbox.isChecked(), self.ipv6_checkbox.isChecked()
        vxlan = self.vxlan_enable_checkbox.isChecked()
        if self._batch_shown == (ipv4, ipv6, vxlan):
            return
        self._batch_shown = (ipv4, ipv6, vxlan)
        self.gateway_octet_combo.setVisible(ipv4)
        self._gateway_as_ipv6.setVisible(not ipv4)
        self.loopback_ipv4_octet_combo.setVisible(ipv4)
        self.loopback_ipv6_hextet_combo.setVisible(ipv6)
        any_ip = ipv4 or ipv6
        row = column = 0
        for (tick, _), cell, shown, whole_line in zip(
                self._batch_items, self._batch_cells,
                (True, True, ipv4, any_ip, ipv6, any_ip, vxlan),
                (False, False, False, False, False, ipv4 and ipv6, True)):
            self._batch_grid.removeWidget(tick)
            self._batch_grid.removeWidget(cell)
            tick.setVisible(shown)
            cell.setVisible(shown)
            if not shown:
                continue
            if whole_line and column:
                row, column = row + 1, 0
            self._batch_grid.addWidget(tick, row, column, Qt.AlignTop)
            self._batch_grid.addWidget(cell, row, column + 1, 1, 4 if whole_line else 1)
            row, column = (row + 1, 0) if whole_line or column else (row, 3)
        self._on_individual_checkbox_toggled()

    @staticmethod
    def _step(combo):
        """10 for "VNI +10" """
        return int(combo.currentText().rpartition("+")[2])

    def _batch_rows(self, numbers):
        """What the devices with these numbers (from 0) get, made with the same
        functions as the devices themselves: (what, a value for each)."""
        def counted(start, tick, increment, combo):
            values = []
            for i in numbers:
                try:
                    values.append(increment(start, i, combo.currentIndex()) if tick.isChecked() else start)
                except ValueError:      # no such address any more
                    values.append("—")
            return values

        def added(start, tick, step):
            return [str(int(start) + i * step) if tick.isChecked() and start.isdecimal() else start
                    for i in numbers]

        def text_of(field):
            return field.text().strip()

        taken = {device.get("device_name") for device in self._existing_devices}
        name = text_of(self.device_name_input) or "device"
        ports, on_each = self.chosen_ports(), self.increment_count.value()
        rows = [
            ("Name", [numbered_name(name, i + 1, taken) for i in numbers]),
            *([("Port", [ports[i // on_each] for i in numbers])] if len(ports) > 1 else []),
            ("VLAN", added(text_of(self.vlan_input), self.increment_checkbox_vlan, 1)),
            ("MAC address", counted(text_of(self.mac_input), self.increment_checkbox_mac,
                                    increment_mac, self.mac_byte_combo)),
        ]
        for ip, increment, combo, gateway_combo, loopback_combo in (
            ("IPv4", increment_ipv4, self.ipv4_octet_combo, self.gateway_octet_combo,
             self.loopback_ipv4_octet_combo),
            ("IPv6", increment_ipv6, self.ipv6_hextet_combo, self.ipv6_hextet_combo,
             self.loopback_ipv6_hextet_combo),
        ):
            family = ip.lower()
            if not getattr(self, f"{family}_checkbox").isChecked():
                continue
            for what, field, tick, at in (
                ("address", f"{family}_input", f"increment_checkbox_{family}", combo),
                ("gateway", f"{family}_gateway_input", "increment_checkbox_gateway", gateway_combo),
                ("loopback", f"loopback_{family}_input", "increment_checkbox_loopback", loopback_combo),
            ):
                rows.append((f"{ip} {what}", counted(
                    text_of(getattr(self, field)), getattr(self, tick), increment, at)))
        if self.vxlan_enable_checkbox.isChecked():
            tick = self.increment_checkbox_vxlan
            rows.append(("VNI", added(text_of(self.vxlan_vni_input), tick,
                                      self._step(self.vxlan_vni_increment_combo))))
            if self._step(self.vxlan_udp_increment_combo):
                rows.append(("VXLAN UDP port", added(text_of(self.vxlan_udp_port_input) or "4789", tick,
                                                     self._step(self.vxlan_udp_increment_combo))))
            ends = [counted(text_of(self.vxlan_local_ip_input), tick, increment_ipv4,
                            self.vxlan_local_octet_combo)]
            ends += [counted(remote.strip(), tick, increment_ipv4, self.vxlan_remote_octet_combo)
                     for remote in text_of(self.vxlan_remote_input).replace(";", ",").split(",")]
            rows.append(("VXLAN endpoints", [f"{local} → {', '.join(remotes)}"
                                             for local, *remotes in zip(*ends)]))
        return rows

    def _refresh_batch(self, *_):
        """Show what can count up and what the first, second and last device get.
        With several ports, that of the second port is in the middle."""
        count = self._total()
        if count < 2 or self.mode == "edit":
            return
        self._place_batch_items()
        middle = self.increment_count.value() if len(self.chosen_ports()) > 1 else 1
        numbers = sorted({0, middle, count - 1})
        rows = self._batch_rows(numbers)
        table = self.batch_preview
        table.setRowCount(len(rows))
        table.setColumnCount(len(numbers))
        table.setHorizontalHeaderLabels([f"Device {i + 1}" for i in numbers])
        table.setVerticalHeaderLabels([what for what, _ in rows])
        for row, (_, values) in enumerate(rows):
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                table.setItem(row, column, item)
        table.setFixedHeight(
            table.horizontalHeader().sizeHint().height()
            + len(rows) * table.verticalHeader().defaultSectionSize() + 2 * table.frameWidth())
        self._set_batch_result_height()
        # The check looks at each device: not for each key that is typed.
        self._problem_timer.start()

    def _show_batch_problem(self):
        """In place of the devices: why they cannot be added."""
        try:
            for _, _, address, mask, gateway, *_ in self._fixed_addresses():
                ipaddress.ip_interface(f"{address}/{mask}")
                ipaddress.ip_address(gateway or address)
            for field in (self.loopback_ipv4_input, self.loopback_ipv6_input):
                if field.isEnabled() and field.text().strip():
                    ipaddress.ip_address(field.text().strip())
            problem = self._batch_problem()
        except ValueError:      # half typed. Add Device says what is wrong.
            problem = ""
        self.batch_problem_label.setText(problem)
        self._batch_result.setCurrentWidget(
            self.batch_problem_label if problem else self.batch_preview)
        self._set_batch_result_height()

    def _set_batch_result_height(self):
        """As high as the table, also for the text: else the form would move
        under the mouse when one takes the place of the other."""
        self._batch_result.setFixedHeight(max(
            self.batch_preview.minimumHeight(),
            self.batch_problem_label.heightForWidth(self._batch_result.width())))

    def _compute_isis_identity(self, loopback_ipv4, ipv4):
        """Resolve the IS-IS NET and System ID the dialog would send.

        Returns ``(area_id, system_id, auto, error)``. ``error`` is None
        or a ``(title, message)`` tuple for QMessageBox.warning; when it
        is set the other fields are meaningless. ``auto`` is True when
        the System ID was derived per device (not operator-supplied).

        v0.5.428: shared by get_values(), validate_and_accept() (so an
        invalid NET / System ID keeps the dialog open instead of being
        found after accept, which crashed the caller) and the upstream
        hint snapshot (so the hint knows this device's own NET).
        """
        # System ID field (empty = auto-assign, see below)
        system_id_input = self.isis_system_id_input.text().strip()

        # Get area_id - if it's a short format like "49.0001", construct full NET format
        area_id_input = self.isis_area_id_input.text().strip() or "49.0001"

        # v0.2.86: validate before constructing the full NET.
        # allow_short_area=True because this dialog accepts the
        # AFI.Area shortcut and pads it; the validator treats
        # anything 2-14 bytes as valid short form. Bail out of
        # submit on hard-invalid input (non-hex chars, NSEL!=00,
        # > 20 bytes…) so the operator sees a clear reason
        # instead of FRR rejecting it 5 seconds later.
        try:
            from utils.isis_net import validate_isis_net
            _isis_err = validate_isis_net(area_id_input,
                                          allow_short_area=True)
            if _isis_err:
                return None, None, False, (
                    "Invalid ISIS Area ID / NET",
                    f"'{area_id_input}' is not a valid ISIS Area ID "
                    f"or NET.\n\n"
                    f"Accepted: short form 'AFI.Area' (e.g. "
                    f"'49.0001') which is padded to a full NET, OR "
                    f"a complete NET like '49.0001.0000.0000.0001.00'.\n\n"
                    f"Error: {_isis_err}",
                )
        except Exception:
            # Helper missing or import failed — don't block the
            # operator. Server-side validation still catches it.
            pass

        # v0.5.428: the System ID now ends up in the NET. Pre-fix a
        # short area was padded with a FIXED ".0000.0000.0001.00"
        # (System ID field ignored), so every device created with
        # defaults got the same NET -> LSDB collisions, back-to-back
        # adjacencies never formed.
        #   * Full NET: kept as-is unless the operator typed a new
        #     System ID (an Edit pre-fill never rewrites it).
        #   * Short area: padded with the System ID field, or -- when
        #     that is empty / the old shared default -- a per-device
        #     System ID derived from loopback IPv4 / IPv4 / MAC
        #     (192.168.1.1 -> 1921.6800.1001).
        # `system_id` is always the one embedded in the NET sent.
        from utils.isis_net import (
            derive_isis_system_id, is_valid_system_id,
            replace_net_system_id, system_id_from_net,
            validate_isis_net as _validate_net,
        )
        _sid_typed = bool(getattr(self, "_isis_system_id_user_edited", False))
        auto = False
        if system_id_input and not is_valid_system_id(system_id_input):
            if _sid_typed:
                return None, None, False, (
                    "Invalid ISIS System ID",
                    f"'{system_id_input}' is not a valid ISIS System ID.\n\n"
                    f"Format: XXXX.XXXX.XXXX (hex), e.g. 1921.6800.1001 - "
                    f"or leave it empty to auto-assign.",
                )
            system_id_input = ""  # stale pre-fill: ignore it
        if _validate_net(area_id_input) is None:
            # Already a full NET
            area_id = area_id_input
            _net_sid = system_id_from_net(area_id_input) or ""
            if (_sid_typed and system_id_input
                    and system_id_input.upper() != _net_sid.upper()):
                area_id = replace_net_system_id(
                    area_id_input, system_id_input) or area_id_input
            system_id = system_id_from_net(area_id) or system_id_input
        else:
            # Short format like "49.0001" -> "49.0001.<system id>.00"
            if system_id_input and (
                    _sid_typed or system_id_input != "0000.0000.0001"):
                system_id = system_id_input
            else:
                system_id = derive_isis_system_id(
                    loopback_ipv4, ipv4, self.mac_input.text().strip(),
                ) or "0000.0000.0001"
                auto = True
            area_id = replace_net_system_id(area_id_input, system_id) or area_id_input
        return area_id, system_id, auto, None

    def _checked_ospf_area(self):
        """(the area with dots, as FRR shows it, None), or (None, (title,
        message)) when there is no such area."""
        area_id = self.ospf_area_id_input.text().strip() or "0.0.0.0"
        try:
            from utils.ospf_area import validate_ospf_area_id
            ok, with_dots, why = validate_ospf_area_id(area_id)
        except Exception:       # the server checks it too
            return area_id, None
        if ok:
            return with_dots, None
        return None, (
            "Invalid OSPF Area ID",
            f"'{area_id}' is not a valid OSPF area "
            f"ID.\n\n"
            f"Accepted forms:\n"
            f"  • Integer 0–4294967295 (e.g. '0', '1')\n"
            f"  • Dotted-decimal A.B.C.D (e.g. "
            f"'0.0.0.0', '0.0.0.1')\n\n"
            f"Error: {why}",
        )

    def _add_own_isis_net_to_hint(self, hint_isis_config, ipv4_on):
        """v0.5.428: put THIS device's own NET / System ID (the values
        get_values() sends) into the upstream-hint snapshot's
        isis_config, so the renderer never suggests a peer NET with the
        device's own System ID. Pre-fix the hint derived the peer NET
        from the same loopback the device's auto System ID now comes
        from -> both ends got the same System ID and the adjacency
        never formed. Returns True when the System ID is auto-derived.
        """
        try:
            area_id, system_id, auto, err = self._compute_isis_identity(
                self.loopback_ipv4_input.text().strip() if ipv4_on else "",
                self.ipv4_input.text().strip() if ipv4_on else "",
            )
        except Exception:
            return False
        if err:
            return False
        hint_isis_config["area_id"] = area_id
        hint_isis_config["system_id"] = system_id
        return bool(auto)

    @staticmethod
    def _rederive_hint_isis_system_ids(devices, ipv4_on):
        """v0.5.428: scale-mode hint snapshots copy device 1's IS-IS
        config. Mirror DevicesTab's batch Add, which re-derives an
        auto-assigned System ID per device from that device's own
        loopback / IPv4 / MAC, so each snapshot carries the System ID
        that device will actually run."""
        try:
            from utils.isis_net import rederive_isis_system_id
            taken = set()
            for i, dev in enumerate(devices):
                cfg = dev.get("isis_config")
                if not cfg:
                    continue
                if i > 0:
                    cfg = rederive_isis_system_id(
                        cfg,
                        loopback_ipv4=dev.get("loopback_ipv4", "") if ipv4_on else "",
                        ipv4=dev.get("ipv4_address", ""),
                        mac=dev.get("mac_address", ""),
                        taken=taken,
                    )
                    dev["isis_config"] = cfg
                taken.add(cfg.get("system_id"))
        except Exception:
            pass

    def get_values(self):
        """Get all form values."""
        ipv4 = self.ipv4_input.text().strip() if self.ipv4_checkbox.isChecked() else ""
        ipv6 = self.ipv6_input.text().strip() if self.ipv6_checkbox.isChecked() else ""
        ipv4_mask = self.ipv4_mask_input.text().strip() if self.ipv4_checkbox.isChecked() else ""
        ipv6_mask = self.ipv6_mask_input.text().strip() if self.ipv6_checkbox.isChecked() else ""
        ipv4_gateway = self.ipv4_gateway_input.text().strip() if self.ipv4_checkbox.isChecked() else ""
        ipv6_gateway = self.ipv6_gateway_input.text().strip() if self.ipv6_checkbox.isChecked() else ""
        loopback_ipv4 = self.loopback_ipv4_input.text().strip() if self.ipv4_checkbox.isChecked() else ""
        loopback_ipv6 = self.loopback_ipv6_input.text().strip() if self.ipv6_checkbox.isChecked() else ""

        ospf_config = None
        bgp_config = None
        isis_config = None
        dhcp_config = None
        dhcp_mode_text = ""
        is_dhcp_enabled = self.dhcp_enable_checkbox.isChecked()
        if is_dhcp_enabled:
            dhcp_mode_text = self.dhcp_mode_combo.currentText().strip().lower() or "client"
        
        # Create config for each enabled protocol (can have both BGP, OSPF, and ISIS)
        if self.isis_enable_checkbox.isChecked():
            # Construct VLAN interface name for ISIS configuration (similar to OSPF)
            base_interface = self.iface_input.text().strip()
            vlan_id = self.vlan_input.text().strip() or "0"
            if vlan_id != "0":
                isis_interface = f"vlan{vlan_id}"
            else:
                isis_interface = base_interface
            
            # v0.5.428: NET + System ID resolution lives in
            # _compute_isis_identity() so validate_and_accept() runs the
            # same checks BEFORE the dialog is accepted (and the upstream
            # hint sees the same NET). get_values() still bails out on an
            # error for direct callers; DevicesTab treats None as "abort".
            area_id, system_id, _sid_auto, _isis_err = self._compute_isis_identity(
                loopback_ipv4, ipv4,
            )
            if _isis_err:
                QMessageBox.warning(self, *_isis_err)
                return None
            self.isis_system_id_auto = _sid_auto

            isis_config = {
                "area_id": area_id,
                "system_id": system_id,
                "level": "Level-2",  # Default level (dialog doesn't have level field, so use default)
                "hello_interval": self.isis_hello_interval_input.text().strip() or "10",
                "hello_multiplier": "3",  # Default (dialog doesn't have this field)
                "metric": "10",  # Default (dialog doesn't have this field)
                "interface": isis_interface,
            }
            # No flag for a family without an address: IS-IS comes on once the
            # device gets one. False is only what the user turned off.
            for ip in ("ipv4", "ipv6"):
                tick = getattr(self, f"isis_toggle_{ip}")
                if tick.available or not tick.chosen:
                    isis_config[f"{ip}_enabled"] = tick.isChecked()
        
        if self.bgp_enable_checkbox.isChecked():
            # Determine neighbor IP based on "Use Loopback IP" checkbox
            use_loopback_ip = self.bgp_use_loopback_checkbox.isChecked()
            
            # Determine IPv4 neighbor IP
            if use_loopback_ip:
                # Use remote loopback IP when "Use Loopback IP" is checked
                neighbor_ipv4 = self.bgp_remote_loopback_ip_input.text().strip() or "192.168.250.1"
            else:
                # Default: use IPv4 gateway as neighbor IP
                neighbor_ipv4 = ipv4_gateway
            
            # Determine IPv6 neighbor IP
            if use_loopback_ip:
                # Use remote loopback IPv6 when "Use Loopback IP" is checked
                neighbor_ipv6 = self.bgp_remote_loopback_ipv6_input.text().strip() or "2001:ff00:250::1"
            else:
                # Default: use IPv6 gateway as neighbor IP
                neighbor_ipv6 = ipv6_gateway
            
            _bgp_v4_on = self.bgp_toggle_ipv4.is_on()
            _bgp_v6_on = self.bgp_toggle_ipv6.is_on()
            bgp_config = {
                "bgp_asn": self.bgp_local_as_input.text().strip(),
                "bgp_remote_asn": self.bgp_remote_as_input.text().strip(),
                "mode": self.bgp_type_combo.currentData(),
                "bgp_keepalive": "30",
                "bgp_hold_time": "90",
                "ipv4_enabled": _bgp_v4_on,
                "ipv6_enabled": _bgp_v6_on,
                "local_ip": ipv4,  # Use device IP as local IP
                "use_loopback_ip": use_loopback_ip,
                "bgp_remote_loopback_ip": self.bgp_remote_loopback_ip_input.text().strip(),
                "bgp_remote_loopback_ipv6": self.bgp_remote_loopback_ipv6_input.text().strip()
            }
            # An empty neighbor would end up as such in the FRR config.
            if _bgp_v4_on and neighbor_ipv4:
                bgp_config["peer_ip"] = neighbor_ipv4
                bgp_config["bgp_neighbor_ipv4"] = neighbor_ipv4
            if _bgp_v6_on and neighbor_ipv6:
                bgp_config["bgp_neighbor_ipv6"] = neighbor_ipv6
        
        if self.ospf_enable_checkbox.isChecked():
            # Construct VLAN interface name for OSPF configuration
            base_interface = self.iface_input.text().strip()
            vlan_id = self.vlan_input.text().strip() or "0"
            if vlan_id != "0":
                ospf_interface = f"vlan{vlan_id}"
            else:
                ospf_interface = base_interface
            
            area_id, _ospf_err = self._checked_ospf_area()
            if _ospf_err:
                QMessageBox.warning(self, *_ospf_err)
                return None
            ospf_config = {
                "area_id": area_id,
                "area_id_ipv4": area_id,  # Initialize from area_id
                "area_id_ipv6": area_id,  # Initialize from area_id
                "router_id": self.ospf_router_id_input.text().strip(),
                "hello_interval": self.ospf_hello_interval_input.text().strip() or "10",
                "dead_interval": self.ospf_dead_interval_input.text().strip() or "40",
                "graceful_restart": self.ospf_graceful_restart_checkbox.isChecked(),
                "interface": ospf_interface,
                "ipv4_enabled": self.ospf_toggle_ipv4.is_on(),
                "ipv6_enabled": self.ospf_toggle_ipv6.is_on(),
            }

        if is_dhcp_enabled:
            dhcp_config = {"mode": dhcp_mode_text}
            dhcp_config["ipv4_enabled"] = self.dhcp_ipv4_enabled_checkbox.isChecked()
            dhcp_config["ipv6_enabled"] = self.dhcp_ipv6_enabled_checkbox.isChecked()

            # Derive interface hint for DHCP helpers
            base_interface = self.iface_input.text().strip()
            vlan_id = (self.vlan_input.text().strip() or "0")
            if base_interface:
                dhcp_interface = f"vlan{vlan_id}" if vlan_id and vlan_id != "0" else base_interface
                dhcp_config["interface"] = dhcp_interface

            if dhcp_mode_text == "server":
                ipv4_enabled = dhcp_config["ipv4_enabled"]
                ipv6_enabled = dhcp_config["ipv6_enabled"]

                # v0.5.229 (audit B5): emit ALL scalar keys the dialog
                # owns even when empty. Pre-fix, blank fields didn't
                # reach the merge, so "cleared field" silently fell
                # back to the stored value. Now empty → explicit clear
                # (widgets/devices_tab._merge_dhcp_configs writes the
                # empty value through).
                if ipv4_enabled:
                    pool_start = self.dhcp_pool_start_input.text().strip()
                    pool_end = self.dhcp_pool_end_input.text().strip()
                    lease_time = self.dhcp_lease_time_input.text().strip()
                    gateway_value = ipv4_gateway or ""
                    gateway_route_value = self.dhcp_gateway_route_input.text().strip()

                    dhcp_config["pool_start"] = pool_start
                    dhcp_config["pool_end"] = pool_end
                    dhcp_config["pool_range"] = (
                        f"{pool_start}-{pool_end}" if pool_start and pool_end else ""
                    )
                    dhcp_config["lease_time"] = lease_time
                    dhcp_config["gateway"] = gateway_value
                    dhcp_config["gateway_route"] = gateway_route_value
                    # v0.5.296 (audit relay-ui): persist the relay_return_hop
                    # so v0.5.245 relay-mode skip + v0.5.295 anchor-replay
                    # propagation both see the operator'''s intent.
                    dhcp_config["relay_return_hop"] = (
                        self.dhcp_relay_return_hop_input.text().strip()
                    )
                    # v0.5.315 (audit dhcp-pool-router-vs-relay-return-hop):
                    # persist the pool_router — the router IP advertised
                    # to clients in the DHCP OFFER (dnsmasq's dhcp-option=3).
                    # Distinct from `gateway` (server's own iface gw) and
                    # `relay_return_hop` (server-side path back to the relay);
                    # this is the CLIENT-SUBNET gateway. Empty → backend
                    # falls back to `gateway` (direct-attached mode where
                    # server + clients share L2).
                    dhcp_config["pool_router"] = (
                        self.dhcp_pool_router_input.text().strip()
                    )

                if ipv6_enabled:
                    pool6_start = self.dhcp6_pool_start_input.text().strip()
                    pool6_end = self.dhcp6_pool_end_input.text().strip()
                    prefix6 = self.dhcp6_prefix_input.text().strip()
                    lease6 = self.dhcp6_lease_time_input.text().strip()
                    server6 = self.dhcp6_server_ip_input.text().strip()
                    gateway6 = self.dhcp6_gateway_input.text().strip()
                    routes6_text = self.dhcp6_gateway_route_input.text().strip()

                    dhcp_config["ipv6_pool_start"] = pool6_start
                    dhcp_config["ipv6_pool_end"] = pool6_end
                    dhcp_config["ipv6_prefix"] = prefix6
                    dhcp_config["ipv6_pool_range"] = (
                        f"{pool6_start}-{pool6_end}" if pool6_start and pool6_end else ""
                    )
                    dhcp_config["ipv6_lease_time"] = lease6
                    dhcp_config["ipv6_server_ip"] = server6
                    dhcp_config["ipv6_gateway"] = gateway6
                    if routes6_text:
                        routes_tokens = [
                            token.strip()
                            for token in routes6_text.replace(";", ",").split(",")
                            if token.strip()
                        ]
                        dhcp_config["ipv6_gateway_route"] = routes_tokens
                    else:
                        # explicit clear
                        dhcp_config["ipv6_gateway_route"] = []
            else:
                # Allow hostname hint for dhclient; fall back to device name
                hostname = self.device_name_input.text().strip()
                if hostname:
                    dhcp_config["hostname"] = hostname

            if dhcp_mode_text == "client":
                # Ignore user-provided static IP settings when DHCP client mode is selected
                ipv4 = ""
                ipv6 = ""
                ipv4_mask = ""
                ipv6_mask = ""
                ipv4_gateway = ""
                ipv6_gateway = ""
                # v0.5.217 (audit fix B): do NOT wipe bgp_config just
                # because DHCP-client is on. Pre-fix, `bgp_config = {}`
                # silently dropped whatever BGP config the operator
                # enabled alongside DHCP-client — downstream treats
                # empty-dict as "no BGP" and the protocol never comes
                # up, matching a real complaint on JNPR-MAC-HWXVX1.
                # If both are checked, that's the operator's explicit
                # intent (DHCP for the interface address, static
                # loopbacks + BGP over the leased link). Surface a
                # warning so they see the interaction rather than
                # silently losing config.
                if bgp_config:
                    try:
                        QMessageBox.warning(
                            self,
                            "DHCP-client + BGP",
                            "This device has both DHCP-client mode and BGP "
                            "enabled. The interface IPv4/IPv6 addresses will "
                            "be leased from DHCP, but BGP will still be "
                            "configured against those leased addresses. Ensure "
                            "the BGP neighbor and local addresses are "
                            "reachable once the lease arrives.",
                        )
                    except Exception:
                        # Non-GUI test paths — best effort only.
                        pass

        return (
            self.device_name_input.text().strip(),
            self.iface_input.text().strip(),
            self.mac_input.text().strip(),
            ipv4,
            ipv6,
            ipv4_mask,
            ipv6_mask,
            self.vlan_input.text().strip(),
            self.mtu_input.text().strip() or "1500",  # MTU field, default to 1500
            ipv4_gateway,
            ipv6_gateway,
            self.increment_checkbox_mac.isChecked(),
            self.increment_checkbox_ipv4.isChecked(),
            self.increment_checkbox_ipv6.isChecked(),
            self.increment_checkbox_gateway.isChecked(),
            self.increment_checkbox_vlan.isChecked(),
            self.increment_checkbox_vxlan.isChecked(),
            self.increment_count.value(),
            ospf_config,
            bgp_config,
            dhcp_config,
            self.ipv4_octet_combo.currentIndex(),    # 0=4th, 1=3rd, 2=2nd, 3=1st
            self.ipv6_hextet_combo.currentIndex(),   # 0=8th, 1=7th, ..., 7=1st
            self.mac_byte_combo.currentIndex(),      # 0=6th, 1=5th, ..., 5=1st
            self.gateway_octet_combo.currentIndex(),  # 0=4th, 1=3rd, 2=2nd, 3=1st
            False,  # incr_dhcp_pool - no longer supported
            2,  # dhcp_pool_octet_index - default to 2nd octet (not used when incr_dhcp_pool is False)
            self.increment_checkbox_loopback.isChecked(),  # Loopback increment checkbox
            self.loopback_ipv4_octet_combo.currentIndex(),  # 0=4th, 1=3rd, 2=2nd, 3=1st
            self.loopback_ipv6_hextet_combo.currentIndex(),  # 0=8th, 1=7th, ..., 7=1st
            loopback_ipv4,
            loopback_ipv6,
            isis_config,
            self.vxlan_vni_increment_combo.currentIndex(),  # 0=+1, 1=+10, 2=+100, 3=+1000
            self.vxlan_local_octet_combo.currentIndex(),  # 0=4th, 1=3rd, 2=2nd, 3=1st
            self.vxlan_remote_octet_combo.currentIndex(),  # 0=4th, 1=3rd, 2=2nd, 3=1st
            self.vxlan_udp_increment_combo.currentIndex()  # 0=+0, 1=+1, 2=+10, 3=+100
        )

    def get_vxlan_config(self):
        """Return VXLAN configuration if enabled."""
        config = self._collect_vxlan_config()
        return config if config else None

    def set_vxlan_values(self, vxlan_config):
        """Populate VXLAN fields when editing device."""
        # v0.5.428: every VXLAN added in the client is stored as {"tunnels":
        # [...]}. The fields have room for the first; they stayed empty.
        tunnels = (vxlan_config or {}).get("tunnels")
        if tunnels:
            vxlan_config = tunnels[0]
        # The server's database has a config without a VNI for a device
        # without VXLAN. Ticked with that, the dialog cannot be saved.
        if not vxlan_config or not vxlan_config.get("vni"):
            self.vxlan_enable_checkbox.setChecked(False)
            self.vxlan_vni_input.clear()
            self.vxlan_remote_input.clear()
            self.vxlan_local_ip_input.clear()
            if hasattr(self, "vxlan_underlay_iface_input"):
                self.vxlan_underlay_iface_input.setText(self.iface_input.text())
            self.vxlan_udp_port_input.setText("4789")
            self.vxlan_vlan_id_input.clear()
            if hasattr(self, "vxlan_bridge_svi_ip_input"):
                self.vxlan_bridge_svi_ip_input.clear()
            return

        self.vxlan_enable_checkbox.setChecked(True)
        vni = vxlan_config.get("vni")
        self.vxlan_vni_input.setText(str(vni) if vni is not None else "")

        remote_values = vxlan_config.get("remote_peers") or vxlan_config.get("remote_endpoints") or []
        if isinstance(remote_values, list):
            self.vxlan_remote_input.setText(", ".join(remote_values))
        else:
            self.vxlan_remote_input.setText(str(remote_values))

        self.vxlan_local_ip_input.setText(vxlan_config.get("local_ip", ""))

        udp_port = vxlan_config.get("udp_port")
        self.vxlan_udp_port_input.setText(str(udp_port) if udp_port else "4789")
        
        vlan_id = vxlan_config.get("vlan_id") or vxlan_config.get("vxlan_vlan_id")
        self.vxlan_vlan_id_input.setText(str(vlan_id) if vlan_id else "")
        
        # Bridge SVI configuration
        if hasattr(self, "vxlan_bridge_svi_ip_input"):
            bridge_svi_ip = vxlan_config.get("bridge_svi_ip") or vxlan_config.get("vxlan_bridge_svi_ip") or vxlan_config.get("bridge_ip")
            # If bridge_svi_subnet exists separately, combine with IP
            bridge_svi_subnet = vxlan_config.get("bridge_svi_subnet") or vxlan_config.get("vxlan_bridge_subnet") or vxlan_config.get("bridge_subnet")
            if bridge_svi_ip and bridge_svi_subnet and '/' not in bridge_svi_ip:
                # Combine IP and subnet if not already combined
                if '/' in bridge_svi_subnet:
                    # Extract prefix length from subnet
                    prefix = bridge_svi_subnet.split('/')[-1]
                    bridge_svi_ip = f"{bridge_svi_ip}/{prefix}"
                else:
                    bridge_svi_ip = f"{bridge_svi_ip}/{bridge_svi_subnet}"
            self.vxlan_bridge_svi_ip_input.setText(bridge_svi_ip if bridge_svi_ip else "")

    def _collect_vxlan_config(self):
        if not getattr(self, "vxlan_enable_checkbox", None):
            return {}
        if not self.vxlan_enable_checkbox.isChecked():
            return {}

        vni_text = self.vxlan_vni_input.text().strip()
        remote_text = self.vxlan_remote_input.text().strip()
        local_ip = self.vxlan_local_ip_input.text().strip()
        udp_port_text = self.vxlan_udp_port_input.text().strip()
        vlan_id_text = self.vxlan_vlan_id_input.text().strip()
        bridge_svi_ip_text = self.vxlan_bridge_svi_ip_input.text().strip() if hasattr(self, "vxlan_bridge_svi_ip_input") else ""

        config = {"enabled": True}
        if vni_text:
            config["vni"] = int(vni_text)

        remote_peers = [
            token.strip()
            for token in remote_text.replace(";", ",").split(",")
            if token.strip()
        ]
        if remote_peers:
            config["remote_peers"] = remote_peers

        if local_ip:
            config["local_ip"] = local_ip
        
        if vlan_id_text:
            try:
                config["vlan_id"] = int(vlan_id_text)
            except ValueError:
                pass  # Invalid VLAN ID, skip it
        
        # Bridge SVI configuration - extract IP and subnet from single field
        if bridge_svi_ip_text:
            # If format is "IP/subnet" (e.g., "10.0.0.100/24"), split it
            if '/' in bridge_svi_ip_text:
                parts = bridge_svi_ip_text.split('/', 1)
                config["bridge_svi_ip"] = parts[0]
                config["bridge_svi_subnet"] = parts[1]
            else:
                # Just IP provided, use default /24 subnet
                config["bridge_svi_ip"] = bridge_svi_ip_text
                config["bridge_svi_subnet"] = "24"
        
        base_interface = self.iface_input.text().strip()
        vlan_id = self.vlan_input.text().strip() or "0"
        if base_interface:
            config["underlay_interface"] = base_interface
        overlay_iface = base_interface
        if vlan_id and vlan_id != "0":
            overlay_iface = f"vlan{vlan_id}"
        config["overlay_interface"] = overlay_iface
        if udp_port_text:
            config["udp_port"] = int(udp_port_text)

        return config
    
    def validate_gateway_subnet(self, device_ip, device_mask, gateway):
        """Validate that the gateway is in the same subnet as the device IP."""
        if not gateway or not device_ip or device_mask is None:
            return True, ""  # Empty values are allowed
        
        try:
            if '.' in device_ip:  # IPv4
                device_network = ipaddress.IPv4Network(f"{device_ip}/{device_mask}", strict=False)
                gateway_ip = ipaddress.IPv4Address(gateway)
                if gateway_ip not in device_network:
                    return False, f"Gateway {gateway} is not in the same subnet as device IP {device_ip}/{device_mask}"
            else:  # IPv6
                device_network = ipaddress.IPv6Network(f"{device_ip}/{device_mask}", strict=False)
                gateway_ip = ipaddress.IPv6Address(gateway)
                if gateway_ip not in device_network:
                    return False, f"Gateway {gateway} is not in the same subnet as device IP {device_ip}/{device_mask}"
            
            return True, ""
        except (ipaddress.AddressValueError, ValueError) as e:
            return False, f"Invalid IP address or network configuration: {e}"
    
    def _open_upstream_hint_dialog(self):
        """Snapshot the dialog's current state into a device_data dict
        and open the Juniper / Cisco IOS / Arista hint modal.

        Reads live — the operator gets whatever they've typed so far,
        even if it hasn't been saved yet. Works pre- and post-Save.
        """
        try:
            device_data = self._snapshot_for_upstream_hint()
        except Exception:
            device_data = {}
        try:
            from widgets.upstream_hint_dialog import UpstreamHintDialog
        except Exception as exc:
            try:
                QMessageBox.warning(
                    self, "Upstream Hint",
                    f"Could not load upstream-hint dialog: {exc}",
                )
            finally:
                return
        UpstreamHintDialog(device_data, self).exec_()

    def _snapshot_for_upstream_hint(self) -> dict:
        """Read every field the hint renderer needs. Silent about
        fields the dialog doesn't have — the renderer's alternate-
        key lookup treats missing keys as empty."""
        def txt(name):
            w = getattr(self, name, None)
            try:
                return w.text().strip() if w is not None else ""
            except Exception:
                return ""

        def checked(name):
            w = getattr(self, name, None)
            try:
                return bool(w.isChecked()) if w is not None else False
            except Exception:
                return False

        ipv4_on = checked("ipv4_checkbox")
        ipv6_on = checked("ipv6_checkbox")

        data = {
            "device_name":     txt("device_name_input"),
            "interface":       txt("iface_input"),
            "vlan":            txt("vlan_input"),
            "mac_address":     txt("mac_input"),
            "ipv4_address":    txt("ipv4_input") if ipv4_on else "",
            "ipv4_mask":       txt("ipv4_mask_input") or "24",
            "ipv4_gateway":    txt("ipv4_gateway_input") if ipv4_on else "",
            "ipv6_address":    txt("ipv6_input") if ipv6_on else "",
            "ipv6_mask":       txt("ipv6_mask_input") or "64",
            "ipv6_gateway":    txt("ipv6_gateway_input") if ipv6_on else "",
            "loopback_ipv4":   txt("loopback_ipv4_input"),
            "loopback_ipv6":   txt("loopback_ipv6_input"),
        }

        if checked("bgp_enable_checkbox"):
            data["bgp_config"] = {
                "bgp_local_as":  txt("bgp_local_as_input"),
                "bgp_remote_asn": txt("bgp_remote_as_input"),
                "bgp_hold_time": txt("bgp_hold_time_input") or "90",
                "bgp_keepalive": txt("bgp_keepalive_input") or "30",
                "ipv4_enabled":  ipv4_on,
                "ipv6_enabled":  ipv6_on,
            }

        if checked("ospf_enable_checkbox"):
            data["ospf_config"] = {
                "area_id":        txt("ospf_area_id_input") or "0.0.0.0",
                "hello_interval": txt("ospf_hello_interval_input") or "10",
                "dead_interval":  txt("ospf_dead_interval_input") or "40",
                "ipv4_enabled":   ipv4_on,
                "ipv6_enabled":   ipv6_on,
            }

        _isis_sid_auto = False
        if checked("isis_enable_checkbox"):
            data["isis_config"] = {
                "isis_area":  txt("isis_area_input") or "CORE",
                "isis_net":   txt("isis_net_input"),
                "isis_level": (
                    self.isis_level_combo.currentText()
                    if hasattr(self, "isis_level_combo") else "level-2-only"
                ),
            }
            # v0.5.428: + this device's own NET, see the helper.
            _isis_sid_auto = self._add_own_isis_net_to_hint(data["isis_config"], ipv4_on)

        # v0.5.325 (audit rocev2-vxlan-upstream-hint): emit
        # rocev2_config so the renderer can add the switch-side
        # RoCEv2 classifier + PFC stanza when RoCEv2 is enabled.
        # Without this, netgen produces RoCE packets but the
        # switch doesn't classify them → PFC never engages →
        # RDMA writes hang under any congestion.
        if checked("rocev2_enable_checkbox"):
            data["rocev2_config"] = {
                "rocev2_priority": txt("rocev2_priority_input") or "3",
                "rocev2_dscp":     txt("rocev2_dscp_input") or "26",
                "rocev2_udp_port": txt("rocev2_udp_port_input") or "4791",
            }

        # v0.5.325: emit vxlan_config so the renderer can add the
        # switch-side VNI-to-VLAN mapping + VTEP peer list. Without
        # this, netgen's VXLAN packets leave the box but the
        # upstream has no VTEP peering to complete the tunnel.
        if checked("vxlan_enable_checkbox"):
            _remote_raw = txt("vxlan_remote_input")
            _remote_list = [
                r.strip() for r in _remote_raw.replace(";", ",").split(",")
                if r.strip()
            ]
            data["vxlan_config"] = {
                "vni":           txt("vxlan_vni_input") or "10010",
                "local_ip":      txt("vxlan_local_ip_input"),
                "remote_peers":  _remote_list,
                "udp_port":      txt("vxlan_udp_port_input") or "4789",
                "vlan_id":       txt("vxlan_vlan_id_input"),
            }

        # v0.5.318 (audit dhcp-client-upstream-relay-hint): emit
        # dhcp_config so the renderer can add the dhcp-relay
        # stanza when this device is a DHCP client. Client mode
        # is the only shape that needs an upstream relay agent;
        # Server + Client-not-selected leave dhcp_config empty
        # or with mode="server" and the renderer suppresses.
        _dhcp_on = checked("dhcp_enable_checkbox")
        if _dhcp_on and hasattr(self, "dhcp_mode_combo"):
            _mode = (self.dhcp_mode_combo.currentText() or "").strip().lower()
            data["dhcp_mode"] = _mode
            # v0.5.345 (audit dhcp-hint-flag-source-fix): v0.5.343
            # forwarded the device-level `ipv4_checkbox` /
            # `ipv6_checkbox`, but for a DHCP client those are
            # unrelated to which FAMILIES the client should solicit.
            # A DHCP-client device that leaves both device-level
            # checkboxes off (because DHCP is the source of truth
            # for its IPs) then got EMPTY relay stanzas — regression
            # observed by operator on srv06 2026-09-15 (v0.5.343
            # emitted the header + iface but no relay block).
            # Use the DHCP-specific enables instead:
            # `dhcp_ipv4_enabled_checkbox` / `dhcp_ipv6_enabled_checkbox`.
            _dhcp_v4_on = checked("dhcp_ipv4_enabled_checkbox")
            _dhcp_v6_on = checked("dhcp_ipv6_enabled_checkbox")
            # Backward-compat fallback: pre-v0.5.231 dialogs had no
            # DHCP-specific v4/v6 checkboxes. If the widget is absent
            # (getattr returned None → checked() returned False for
            # BOTH), fall back to the device-level checkboxes so
            # legacy dialogs don't emit blank stanzas.
            if not _dhcp_v4_on and not _dhcp_v6_on:
                _dhcp_v4_on = ipv4_on
                _dhcp_v6_on = ipv6_on
            data["dhcp_config"] = {
                "mode": _mode,
                # v0.5.343 (audit dhcpv6-relay-hint-flag-propagation):
                # forward the dialog's ipv4/ipv6 checkbox state into
                # `dhcp_config` so v0.5.341's `_dhcp_relay_stanza` can
                # emit the v6 relay block for v6-only / dual-stack
                # DHCP-client devices. Pre-fix, dhcp_config carried
                # only `mode` — the renderer's default (v4-only)
                # kicked in for every hint, so a v6-only client got
                # a v4-only relay stanza. Operator on srv06 2026-09-15
                # pasted a hint for a "netgen-device on VLAN 10" and
                # only the v4 block appeared despite the device being
                # v6-only.
                "ipv4_enabled": _dhcp_v4_on,
                "ipv6_enabled": _dhcp_v6_on,
                # `pool_router` (v0.5.315) doubles as a hint for
                # the DHCP-server IP when the operator has
                # already filled it out — but the SERVER's IP
                # lives on the SERVER's dialog. On a CLIENT
                # dialog there's no source of truth, so the
                # renderer falls back to a <DHCP-SERVER-IP>
                # placeholder unless upstream_server_hint is set.
            }

        # v0.5.319 (audit upstream-hint-scale): Number of devices
        # can turn ONE dialog into N devices (up to
        # 10000). Pre-fix, the upstream-hint dialog only saw the
        # BASE device — a scale of 100 got exactly one stanza and
        # the operator had to extrapolate. Expand into a list of
        # N snapshots by delegating to utils.upstream_hints.
        # expand_for_scale, then render_all walks the list and emits
        # N per-device stanzas. Count == 1 returns the single-dict
        # form (backward compat with pre-v0.5.319 callers).
        _incr_count = 1
        try:
            _incr_count = self._total()
        except (AttributeError, TypeError, ValueError):
            _incr_count = 1
        if _incr_count > 1:
            def _combo_idx(name):
                w = getattr(self, name, None)
                try:
                    return int(w.currentIndex()) if w is not None else 0
                except Exception:
                    return 0
            increment_meta = {
                "count": _incr_count,
                "mac": {
                    "on":       checked("increment_checkbox_mac"),
                    "byte_idx": _combo_idx("mac_byte_combo"),
                },
                "ipv4": {
                    "on":        checked("increment_checkbox_ipv4"),
                    "octet_idx": _combo_idx("ipv4_octet_combo"),
                },
                "ipv6": {
                    "on":         checked("increment_checkbox_ipv6"),
                    "hextet_idx": _combo_idx("ipv6_hextet_combo"),
                },
                "gateway": {
                    "on":        checked("increment_checkbox_gateway"),
                    "octet_idx": _combo_idx("gateway_octet_combo"),
                },
                "vlan": {
                    "on": checked("increment_checkbox_vlan"),
                },
                # v0.5.324 (audit scale-auto-increment): loopback
                # increment MUST be wired here — pre-fix the meta
                # dict omitted the "loopback" key entirely so
                # `expand_for_scale` had no way to increment even
                # when the Loopback checkbox was ticked. Result:
                # N devices with the same loopback → same OSPF/BGP
                # router-id → SCALE COLLISION WARNING fired without
                # a code-side path to fix it.
                "loopback": {
                    "on":            checked("increment_checkbox_loopback"),
                    "ipv4_octet_idx":  _combo_idx("loopback_ipv4_octet_combo"),
                    "ipv6_hextet_idx": _combo_idx("loopback_ipv6_hextet_combo"),
                },
            }
            try:
                from utils.upstream_hints import expand_for_scale
                _devs = expand_for_scale(data, increment_meta)
                _ports = self.chosen_ports()
                for i, dev in enumerate(_devs if len(_ports) > 1 else ()):
                    dev["interface"] = _ports[i // self.increment_count.value()]
                if _isis_sid_auto:  # v0.5.428
                    self._rederive_hint_isis_system_ids(_devs, ipv4_on)
                return _devs
            except Exception:
                # Fall through — single-device form remains valid.
                pass

        return data

    def _refuse(self, field, title, text):
        """Say what is wrong and lead to the field that needs a change."""
        QMessageBox.warning(self, title, text)
        field.setFocus()
        if hasattr(field, "selectAll"):
            field.selectAll()
        self._scroll_to(field)

    @staticmethod
    def _without_address(*fields):
        """The first of these fields that has no IP address, else the last."""
        for field in fields:
            try:
                ipaddress.ip_address(field.text().strip())
            except ValueError:
                return field
        return fields[-1]

    def validate_and_accept(self):
        """Validate the form data before accepting the dialog."""
        # Get form values
        device_name = self.device_name_input.text().strip()
        mac = self.mac_input.text().strip()
        ipv4 = self.ipv4_input.text().strip() if self.ipv4_checkbox.isChecked() else ""
        ipv6 = self.ipv6_input.text().strip() if self.ipv6_checkbox.isChecked() else ""
        ipv4_mask = self.ipv4_mask_input.text().strip() if self.ipv4_checkbox.isChecked() else ""
        ipv6_mask = self.ipv6_mask_input.text().strip() if self.ipv6_checkbox.isChecked() else ""
        # Gateway values will be extracted separately below

        # Audit LOW #15: device names flow into shell-like contexts on
        # the server side (FRR container names, sysctl, ip/route
        # commands), so accept only an obviously safe subset of
        # characters. Empty name is fine — the model assigns a
        # default ("device1", "device2", …); we only need to police
        # explicit user input.
        if device_name:
            if len(device_name) > 64:
                self._refuse(
                    self.device_name_input, "Validation Error",
                    "Device name must be 64 characters or fewer.",
                )
                return
            import re as _re
            if not _re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", device_name):
                self._refuse(
                    self.device_name_input, "Validation Error",
                    "Device name may only contain letters, digits, '.', "
                    "'-', and '_', and must start with a letter or digit. "
                    "Spaces, slashes, and shell metacharacters are not "
                    "allowed (the name is used in shell commands on the "
                    "server side).",
                )
                return

        port_problem = self.iface_input.problem()
        if port_problem:
            self._refuse(self.iface_input, "Validation Error", port_problem)
            return
        self.iface_input.tidy()
        iface = self.chosen_ports()[0]      # _batch_trouble() looks at the others

        if not mac:
            self._refuse(self.mac_input, "Validation Error", "MAC address is required.")
            return
        if not self.mac_input.hasAcceptableInput():
            self._refuse(
                self.mac_input, "Validation Error",
                f"'{mac}' is no MAC address for a device. It has six bytes, like "
                f"02:00:00:00:00:01, and is neither broadcast nor multicast (the "
                f"first byte is even).")
            return

        # The fields also hold what is only half typed or too large.
        numbers = [("VLAN", self.vlan_input, "", 0, 4094),
                   ("MTU", self.mtu_input, "1500", 68, 9216)]
        if self.bgp_enable_checkbox.isChecked():
            numbers += [("BGP Local AS", self.bgp_local_as_input, "", 1, 4294967295),
                        ("BGP Remote AS", self.bgp_remote_as_input, "", 1, 4294967295)]
        for label, field, default, low, high in numbers:
            text = field.text().strip() or default
            if not (re.fullmatch("[0-9]+", text) and low <= int(text) <= high):
                self._refuse(field, "Validation Error",
                                    f"{label} must be a number from {low} to {high}.")
                return
        
        if self.bgp_enable_checkbox.isChecked():
            local_as, remote_as = int(self.bgp_local_as_input.text()), int(self.bgp_remote_as_input.text())
            if self.bgp_type_combo.currentData() == "eBGP" and local_as == remote_as:
                self._refuse(
                    self.bgp_remote_as_input, "Validation Error",
                    f"eBGP is between two different AS numbers, but Local AS and Remote AS "
                    f"are both {local_as}.\n\nChange one of them, or choose iBGP as the type.")
                return
            if self.bgp_type_combo.currentData() == "iBGP" and local_as != remote_as:
                self._refuse(
                    self.bgp_type_combo, "Validation Error",
                    f"iBGP is inside one AS, but Local AS is {local_as} and Remote AS is "
                    f"{remote_as}.\n\nChoose eBGP as the type, or use the same number for both.")
                return
        # In Edit such a device may be there already.
        if self.mode != "edit" and not any(self._device_families()):
            for name, tick in (("BGP", self.bgp_enable_checkbox), ("OSPF", self.ospf_enable_checkbox)):
                if tick.isChecked():
                    client = self._is_dhcp_client()
                    self._refuse(
                        self.dhcp_ipv4_enabled_checkbox if client else self.ipv4_checkbox,
                        "Validation Error",
                        f"{name} needs an address, and this device has neither IPv4 nor IPv6.\n\n"
                        f"Tick one of them under {'DHCP' if client else 'Addresses'}, or untick {name}.")
                    return

        # Get gateway values
        ipv4_gateway = self.ipv4_gateway_input.text().strip() if self.ipv4_checkbox.isChecked() else ""
        ipv6_gateway = self.ipv6_gateway_input.text().strip() if self.ipv6_checkbox.isChecked() else ""
        
        # Validate IP addresses and subnet consistency
        if ipv4:
            try:
                ipaddress.IPv4Address(ipv4)
                if ipv4_mask:
                    try:
                        mask_val = int(ipv4_mask)
                        if mask_val < 0 or mask_val > 32:
                            self._refuse(self.ipv4_mask_input, "Validation Error", "IPv4 prefix must be between 0 and 32.")
                            return
                        
                        # Validate IPv4 gateway subnet
                        if ipv4_gateway:
                            is_valid, error_msg = self.validate_gateway_subnet(ipv4, mask_val, ipv4_gateway)
                            if not is_valid:
                                self._refuse(self.ipv4_gateway_input, "IPv4 Gateway Validation Error", error_msg)
                                return
                    except ValueError:
                        self._refuse(self.ipv4_mask_input, "Validation Error", "IPv4 prefix must be a valid number.")
                        return
            except ipaddress.AddressValueError:
                self._refuse(self.ipv4_input, "Validation Error", "Invalid IPv4 address format.")
                return
        
        if ipv6:
            try:
                ipaddress.IPv6Address(ipv6)
                if ipv6_mask:
                    try:
                        mask_val = int(ipv6_mask)
                        if mask_val < 0 or mask_val > 128:
                            self._refuse(self.ipv6_mask_input, "Validation Error", "IPv6 prefix must be between 0 and 128.")
                            return
                        
                        # Validate IPv6 gateway subnet
                        if ipv6_gateway:
                            is_valid, error_msg = self.validate_gateway_subnet(ipv6, mask_val, ipv6_gateway)
                            if not is_valid:
                                self._refuse(self.ipv6_gateway_input, "IPv6 Gateway Validation Error", error_msg)
                                return
                    except ValueError:
                        self._refuse(self.ipv6_mask_input, "Validation Error", "IPv6 prefix must be a valid number.")
                        return
            except ipaddress.AddressValueError:
                self._refuse(self.ipv6_input, "Validation Error", "Invalid IPv6 address format.")
                return
        
        # Validate gateway formats if provided
        if ipv4_gateway:
            try:
                ipaddress.IPv4Address(ipv4_gateway)
            except ipaddress.AddressValueError:
                self._refuse(self.ipv4_gateway_input, "Validation Error", "Invalid IPv4 gateway address format.")
                return
                
        if ipv6_gateway:
            try:
                ipaddress.IPv6Address(ipv6_gateway)
            except ipaddress.AddressValueError:
                self._refuse(self.ipv6_gateway_input, "Validation Error", "Invalid IPv6 gateway address format.")
                return

        if self.vxlan_enable_checkbox.isChecked():
            vni_text = self.vxlan_vni_input.text().strip()
            remote_text = self.vxlan_remote_input.text().strip()
            local_ip = self.vxlan_local_ip_input.text().strip()
            udp_port_text = self.vxlan_udp_port_input.text().strip() or "4789"

            if not vni_text:
                self._refuse(self.vxlan_vni_input, "Validation Error", "VXLAN requires a VNI.")
                return
            try:
                vni_val = int(vni_text)
                if vni_val < 1 or vni_val > 16777215:
                    raise ValueError
            except ValueError:
                self._refuse(self.vxlan_vni_input, "Validation Error", "VNI must be an integer between 1 and 16777215.")
                return

            remote_peers = [
                token.strip()
                for token in remote_text.replace(";", ",").split(",")
                if token.strip()
            ]
            if not remote_peers:
                self._refuse(self.vxlan_remote_input, "Validation Error", "Provide at least one remote VXLAN endpoint.")
                return
            for endpoint in remote_peers:
                try:
                    ipaddress.ip_address(endpoint)
                except ValueError:
                    self._refuse(self.vxlan_remote_input, "Validation Error", f"Invalid VXLAN remote endpoint '{endpoint}'.")
                    return

            if local_ip:
                try:
                    ipaddress.ip_address(local_ip)
                except ValueError:
                    self._refuse(self.vxlan_local_ip_input, "Validation Error", "VXLAN local endpoint IP is invalid.")
                    return

            try:
                udp_port_val = int(udp_port_text)
                if udp_port_val < 1 or udp_port_val > 65535:
                    raise ValueError
            except ValueError:
                self._refuse(self.vxlan_udp_port_input, "Validation Error", "VXLAN UDP port must be between 1 and 65535.")
                return

        # v0.5.229 (audit B3): IPv4 pool + gateway-route validation
        # (parity with the IPv6 block below — pre-fix IPv6 had all
        # three checks, IPv4 had zero). Rejects pool_start="abc",
        # pool_start > pool_end, and malformed gateway_route CIDR
        # so dnsmasq doesn't crash opaquely later with device stuck
        # in State=Failed.
        if (
            self.dhcp_enable_checkbox.isChecked()
            and self.dhcp_mode_combo.currentText().strip().lower() == "server"
            and self.dhcp_ipv4_enabled_checkbox.isChecked()
        ):
            v4_pool_start = self.dhcp_pool_start_input.text().strip()
            v4_pool_end = self.dhcp_pool_end_input.text().strip()
            v4_gw_route = self.dhcp_gateway_route_input.text().strip()
            v4_lease = self.dhcp_lease_time_input.text().strip()
            if v4_pool_start and v4_pool_end:
                try:
                    _s = ipaddress.IPv4Address(v4_pool_start)
                    _e = ipaddress.IPv4Address(v4_pool_end)
                    if int(_s) > int(_e):
                        self._refuse(
                            self.dhcp_pool_start_input, "Validation Error",
                            f"DHCP IPv4 Pool Start ({v4_pool_start}) must be ≤ "
                            f"Pool End ({v4_pool_end}). dnsmasq refuses to launch "
                            "with an inverted range.",
                        )
                        return
                except ipaddress.AddressValueError:
                    self._refuse(
                        self._without_address(self.dhcp_pool_start_input, self.dhcp_pool_end_input), "Validation Error",
                        f"Invalid DHCP IPv4 pool address "
                        f"(start='{v4_pool_start}', end='{v4_pool_end}').",
                    )
                    return
            if v4_gw_route:
                try:
                    ipaddress.ip_network(v4_gw_route, strict=False)
                except ValueError as exc:
                    self._refuse(
                        self.dhcp_gateway_route_input, "Validation Error",
                        f"DHCP IPv4 Gateway Route '{v4_gw_route}' is not a "
                        f"valid CIDR: {exc}",
                    )
                    return
            if v4_lease:
                # v0.5.229 (audit U client-2): reject non-int / non-
                # positive lease times before dnsmasq gets them.
                try:
                    _lt = int(v4_lease)
                    if _lt < 60 or _lt > 4294967295:
                        raise ValueError("out of range")
                except ValueError:
                    self._refuse(
                        self.dhcp_lease_time_input, "Validation Error",
                        f"DHCP IPv4 Lease Time '{v4_lease}' must be a "
                        "positive integer between 60 and 4294967295 seconds.",
                    )
                    return
            # v0.5.315 (audit dhcp-pool-router-vs-relay-return-hop):
            # validate the new Pool Router field. Must be a bare IPv4
            # address (dhcp-option=3 accepts one router IP per pool;
            # no CIDR, no comma-list, no hostname). Empty is legal —
            # backend falls back to `gateway`.
            v4_pool_router = (
                self.dhcp_pool_router_input.text().strip()
                if hasattr(self, "dhcp_pool_router_input") else ""
            )
            if v4_pool_router:
                try:
                    ipaddress.IPv4Address(v4_pool_router)
                except ipaddress.AddressValueError:
                    self._refuse(
                        self.dhcp_pool_router_input, "Validation Error",
                        f"DHCP Pool Router '{v4_pool_router}' is not a "
                        "valid IPv4 address. Enter one bare IP (e.g. "
                        "192.16.30.1) — this is the router advertised "
                        "to clients in the DHCP OFFER (option 3), and "
                        "must be on the client subnet.",
                    )
                    return

        if (
            self.dhcp_enable_checkbox.isChecked()
            and self.dhcp_mode_combo.currentText().strip().lower() == "server"
            and self.dhcp_ipv6_enabled_checkbox.isChecked()
        ):
            pool6_start = self.dhcp6_pool_start_input.text().strip()
            pool6_end = self.dhcp6_pool_end_input.text().strip()
            prefix6 = self.dhcp6_prefix_input.text().strip()
            server6 = self.dhcp6_server_ip_input.text().strip()
            gateway6 = self.dhcp6_gateway_input.text().strip()

            if not pool6_start or not pool6_end or not prefix6:
                self._refuse(
                    self._without_address(
                        self.dhcp6_pool_start_input, self.dhcp6_pool_end_input, self.dhcp6_prefix_input),
                    "Validation Error",
                    "IPv6 DHCP requires pool start, pool end, and prefix length.",
                )
                return
            try:
                start_addr = ipaddress.IPv6Address(pool6_start)
                end_addr = ipaddress.IPv6Address(pool6_end)
                if int(start_addr) > int(end_addr):
                    self._refuse(
                        self.dhcp6_pool_start_input,
                        "Validation Error",
                        "IPv6 pool start must be less than or equal to pool end.",
                    )
                    return
            except ipaddress.AddressValueError:
                self._refuse(self._without_address(self.dhcp6_pool_start_input, self.dhcp6_pool_end_input), "Validation Error", "Invalid IPv6 pool start or end address.")
                return
            try:
                prefix_val = int(prefix6)
                if prefix_val < 0 or prefix_val > 128:
                    raise ValueError
            except ValueError:
                self._refuse(self.dhcp6_prefix_input, "Validation Error", "IPv6 prefix must be between 0 and 128.")
                return
            if server6:
                try:
                    ipaddress.IPv6Address(server6)
                except ipaddress.AddressValueError:
                    self._refuse(self.dhcp6_server_ip_input, "Validation Error", "Invalid server IPv6 address.")
                    return
            if gateway6:
                try:
                    ipaddress.IPv6Address(gateway6)
                except ipaddress.AddressValueError:
                    self._refuse(self.dhcp6_gateway_input, "Validation Error", "Invalid IPv6 gateway address.")
                    return
            routes6_text = self.dhcp6_gateway_route_input.text().strip()
            if routes6_text:
                for token in routes6_text.replace(";", ",").split(","):
                    value = token.strip()
                    if not value:
                        continue
                    try:
                        ipaddress.ip_network(value, strict=False)
                    except ValueError as exc:
                        self._refuse(
                            self.dhcp6_gateway_route_input,
                            "Validation Error",
                            f"Invalid IPv6 gateway route '{value}': {exc}",
                        )
                        return
        
        # Duplicate-address gate. Advisory on the client (the server
        # rejects with HTTP 409 as the backstop) so the operator sees
        # the error before the round-trip. Only fires when the caller
        # supplied a peer list — otherwise we can't compare.
        if self._existing_devices:
            try:
                from utils.address_collision import (
                    find_conflict,
                    find_iface_vlan_conflict,
                )
                loopback_ipv4_val = (
                    self.loopback_ipv4_input.text().strip()
                    if self.loopback_ipv4_input.isEnabled() else ""
                )
                loopback_ipv6_val = (
                    self.loopback_ipv6_input.text().strip()
                    if self.loopback_ipv6_input.isEnabled() else ""
                )
                _vlan_val = self.vlan_input.text().strip() if hasattr(self, "vlan_input") else ""
                _iface_val = iface.strip()
                # Another server can have the same port and VLAN ("TG 1 - ens1f0").
                _tg, _sep, _ = _iface_val.partition(" - ")
                _same_server = [
                    dev for dev in self._existing_devices
                    if not _sep or str(dev.get("interface") or "").partition(" - ")[0].strip() == _tg.strip()
                ]
                _own = next((dev for dev in self._existing_devices if self._exclude_device_id
                             and dev.get("device_id") == self._exclude_device_id), {})
                # normalize "TG 0 - Port: ensXfYnpZ" → "ensXfYnpZ" so
                # the L2-scoped check matches how the server stores it.
                if " - " in _iface_val:
                    _iface_val = _iface_val.split(" - ", 1)[-1].strip()
                if ":" in _iface_val:
                    _iface_val = _iface_val.rsplit(":", 1)[-1].strip()
                _iface_val = _iface_val.split()[-1] if _iface_val.split() else _iface_val
                # (interface, vlan) collision check — mirrors the server
                # gate at run_tgen_server.py:4265-4301. Two devices on
                # the same NIC + same VLAN would share the same L2/L3
                # segment and collide on BGP TCP/179, OSPF raw sockets,
                # and ISIS PF_PACKET binds.
                _iface_vlan_hit = find_iface_vlan_conflict(
                    _iface_val, _vlan_val, _same_server,
                    exclude_id=self._exclude_device_id,
                )
                if _iface_vlan_hit:
                    _peer_id, _peer_name = _iface_vlan_hit
                    self._refuse(
                        self.vlan_input,
                        "Duplicate Interface + VLAN",
                        f"Interface '{_iface_val}' with VLAN "
                        f"'{_vlan_val or '0'}' is already in use by "
                        f"device '{_peer_name or _peer_id}'.\n\n"
                        f"Two devices can share a physical NIC only via "
                        f"different VLAN tags — same (interface, VLAN) "
                        f"would collide on BGP TCP/179, OSPF raw sockets, "
                        f"and ISIS PF_PACKET binds. Change the VLAN tag "
                        f"or pick a different interface.",
                    )
                    return
                _dup_checks = [
                    ("loopback_ipv4", "loopback_ipv4_input", loopback_ipv4_val, None, None),
                    ("loopback_ipv6", "loopback_ipv6_input", loopback_ipv6_val, None, None),
                    ("ipv4_address",  "ipv4_input",          ipv4, _iface_val, _vlan_val),
                    ("ipv6_address",  "ipv6_input",          ipv6, _iface_val, _vlan_val),
                ]
                for _field, _input, _val, _if, _vl in _dup_checks:
                    if not _val:
                        continue
                    # A loopback has to be unique on all servers. One that was
                    # there before must not stop an edit of something else.
                    _peers = (self._existing_devices if _if is None and _val != _own.get(_field)
                              else _same_server)
                    _hit = find_conflict(
                        _field, _val, _peers,
                        exclude_id=self._exclude_device_id,
                        interface=_if, vlan_id=_vl,
                    )
                    if _hit:
                        _peer_id, _peer_name = _hit
                        _label = _field.replace("_", " ")
                        self._refuse(
                            getattr(self, _input),
                            "Duplicate Address",
                            f"{_label} '{_val}' is already in use by "
                            f"device '{_peer_name or _peer_id}'.\n\n"
                            f"Duplicate loopback IPs break OSPF adjacency "
                            f"(both routers get the same router-id) and "
                            f"duplicate interface IPs cause ARP collisions. "
                            f"Pick a different {_label}.",
                        )
                        return
            except Exception:
                # Fail-open on validator errors — server 409 remains.
                pass

        # v0.5.227: DHCP-server mode requires a pool range. Pre-fix,
        # Save+Apply of a Server-mode device with the pool fields
        # blank (or with the DHCP IPv4 subcheckbox off but mode still
        # Server) landed a config with no pool_start/pool_end. dnsmasq
        # refused to launch, the "No Pool" state kicked in, and the
        # operator wondered why the server was down (Server Down /
        # No Pool distinction from v0.5.223 didn't help if the client
        # let a fundamentally unbootable config through). Catch it
        # here so the operator sees the actual problem before submit.
        if (hasattr(self, "dhcp_enable_checkbox")
                and self.dhcp_enable_checkbox.isChecked()
                and hasattr(self, "dhcp_mode_combo")
                and self.dhcp_mode_combo.currentText().strip().lower() == "server"):
            v4_on = (
                hasattr(self, "dhcp_ipv4_enabled_checkbox")
                and self.dhcp_ipv4_enabled_checkbox.isChecked()
            )
            v6_on = (
                hasattr(self, "dhcp_ipv6_enabled_checkbox")
                and self.dhcp_ipv6_enabled_checkbox.isChecked()
            )
            if not v4_on and not v6_on:
                self._refuse(
                    self.dhcp_ipv4_enabled_checkbox, "DHCP Server: no address family",
                    "DHCP mode is Server but neither IPv4 nor IPv6 is "
                    "enabled — dnsmasq needs at least one pool to serve.\n\n"
                    "Tick 'IPv4' or 'IPv6' under DHCP and set a pool range.",
                )
                return
            v4_ok = True
            if v4_on:
                pool_start = self.dhcp_pool_start_input.text().strip()
                pool_end = self.dhcp_pool_end_input.text().strip()
                v4_ok = bool(pool_start and pool_end)
                if not v4_ok:
                    self._refuse(
                        self._without_address(self.dhcp_pool_start_input, self.dhcp_pool_end_input), "DHCP Server: pool range required",
                        "DHCP IPv4 is enabled on a Server-mode device "
                        "but Pool Start / Pool End is blank — dnsmasq "
                        "will refuse to launch and the device will "
                        "sit in 'No Pool' state.\n\n"
                        "Set both Pool Start and Pool End (e.g. "
                        "172.16.30.10 and 172.16.30.200) before Save.",
                    )
                    return
            if v6_on:
                pool6_start = (
                    self.dhcp6_pool_start_input.text().strip()
                    if hasattr(self, "dhcp6_pool_start_input") else ""
                )
                pool6_end = (
                    self.dhcp6_pool_end_input.text().strip()
                    if hasattr(self, "dhcp6_pool_end_input") else ""
                )
                if not (pool6_start and pool6_end):
                    self._refuse(
                        self._without_address(self.dhcp6_pool_start_input, self.dhcp6_pool_end_input), "DHCP Server: IPv6 pool range required",
                        "DHCP IPv6 is enabled on a Server-mode device "
                        "but IPv6 Pool Start / End is blank — dnsmasq "
                        "will refuse to launch.\n\n"
                        "Set both IPv6 Pool Start and Pool End before "
                        "Save.",
                    )
                    return

        # Here and not only in get_values(): once the dialog is closed, what
        # was typed is lost.
        if self.ospf_enable_checkbox.isChecked():
            _ospf_err = self._checked_ospf_area()[1]
            if _ospf_err:
                self._refuse(self.ospf_area_id_input, *_ospf_err)
                return
        if self.isis_enable_checkbox.isChecked():
            _isis_v4_on = self.ipv4_checkbox.isChecked()
            _isis_err = self._compute_isis_identity(
                self.loopback_ipv4_input.text().strip() if _isis_v4_on else "",
                ipv4,
            )[3]
            if _isis_err:
                self._refuse((self.isis_system_id_input if "System ID" in _isis_err[0]
                              else self.isis_area_id_input), *_isis_err)
                return

        field, problem = self._batch_trouble()
        if problem:
            self._refuse(field, "Devices Not Added", problem)
            return

        # All validations passed
        self.accept()

    def _batch_problem(self):
        """Why the server or the network could not take each device of a batch,
        "" when all are fine. What is checked before only is the first one."""
        return self._batch_trouble()[1]

    def _batch_trouble(self):
        """The field to change, and why: see _batch_problem"""
        count, on_each = self._total(), self.increment_count.value()
        if count < 2 or self.mode == "edit":
            return None, ""

        def text_of(field):
            return field.text().strip()

        ports = self.chosen_ports() or [text_of(self.iface_input)]
        vlan = int(text_of(self.vlan_input))
        vlan_counts = self.increment_checkbox_vlan.isChecked()
        if on_each > 1 and not vlan_counts:
            return self.increment_checkbox_vlan, (
                f"All {on_each} devices would use VLAN {vlan} on the same port. The server "
                f"takes only one device for each port and VLAN.\n\n"
                f"Tick VLAN under Several devices, or add one device "
                f"{'for each port' if len(ports) > 1 else 'only'}.")
        if vlan_counts and vlan + count - 1 > 4094:
            return self.vlan_input, (
                f"{count} devices from VLAN {vlan} on need VLANs up to {vlan + count - 1}, "
                f"but the last VLAN is 4094.\n\n"
                f"Choose a lower VLAN, or at most {4095 - vlan} devices.")

        from utils.address_collision import _canonical, _normalize_base_iface

        def port(text):
            return re.match(r"(TG \d+)?", text)[0], _normalize_base_iface(text)

        vlans_in_use = {(port(d.get("interface") or ""), str(d.get("vlan") or "0").strip()):
                        d.get("device_name") for d in self._existing_devices}

        def counted(ticked, increment, start, combo):
            """The value of device i, for each i"""
            place = combo.currentIndex()
            return (lambda i: increment(start, i, place)) if ticked and start else (lambda i: start)

        macs = counted(self.increment_checkbox_mac.isChecked(), increment_mac,
                       text_of(self.mac_input), self.mac_byte_combo)
        loopbacks = []
        for ip, increment, part in (("ipv4", increment_ipv4, "octet"), ("ipv6", increment_ipv6, "hextet")):
            field = f"loopback_{ip}"
            loopback = text_of(getattr(self, f"{field}_input"))
            if loopback and getattr(self, f"{ip}_checkbox").isChecked():
                position = getattr(self, f"{field}_{part}_combo")
                loopbacks.append((
                    counted(self.increment_checkbox_loopback.isChecked(), increment, loopback, position),
                    {_canonical(field, d.get(field)): f"'{d.get('device_name')}'"
                     for d in self._existing_devices}, position))

        endpoints = []
        if self.vxlan_enable_checkbox.isChecked():
            if not self.increment_checkbox_vxlan.isChecked():
                return self.increment_checkbox_vxlan, (
                    f"All {count} devices would use VNI {text_of(self.vxlan_vni_input)}. The server "
                    f"takes only one device for each VNI.\n\n"
                    f"Tick VXLAN under Several devices, which counts the VNI and the endpoints "
                    f"up, or add one device only.")
            for label, field, default, step, last in (
                ("VNI", self.vxlan_vni_input, "", self.vxlan_vni_increment_combo, 16777215),
                ("VXLAN UDP port", self.vxlan_udp_port_input, "4789",
                 self.vxlan_udp_increment_combo, 65535),
            ):
                needed = int(text_of(field) or default) + (count - 1) * self._step(step)
                if needed > last:
                    return field, (
                        f"{count} devices need a {label} up to {needed}, but the last one is "
                        f"{last}.\n\nChoose a lower {label}, a smaller step or fewer devices.")
            endpoints = [
                counted(True, increment_ipv4, address.strip(), combo) for texts, combo in (
                    (text_of(self.vxlan_local_ip_input), self.vxlan_local_octet_combo),
                    (text_of(self.vxlan_remote_input), self.vxlan_remote_octet_combo),
                ) for address in texts.replace(";", ",").split(",")]

        field, problem = self._gateway_or_address_problem(count)
        if problem:
            return field, problem

        for i in range(count):
            here = f"Device {i + 1} of {count}: "
            iface, its_vlan = ports[i // on_each], vlan + i * vlan_counts
            user = vlans_in_use.get((port(iface), str(its_vlan)))
            if user:
                return self.vlan_input, (
                    f"{here}VLAN {its_vlan} on {iface} is already used by '{user}'.\n\n"
                    f"Choose another VLAN{', other ports' if len(ports) > 1 else ''} or fewer devices.")
            try:
                mac = macs(i)
                if is_multicast_mac(mac):
                    return self.mac_byte_combo, (
                        f"{here}{mac} is a multicast address, which no device can have.\n\n"
                        f"Count the MAC address at another position, or choose fewer devices.")
                for endpoint in endpoints:
                    endpoint(i)
                for addresses, users, position in loopbacks:
                    ip = ipaddress.ip_address(addresses(i))
                    address = str(ip)
                    if not can_be_an_address(ip):
                        return position, (
                            f"{here}{address} is no address for a loopback.\n\n"
                            f"Count it at another position, or choose fewer devices.")
                    if address in users:
                        return self.increment_checkbox_loopback, (
                            f"{here}loopback {address} is already used by {users[address]}.\n\n"
                            f"Tick Loopback under Several devices, or choose another one.")
                    users[address] = f"device {i + 1}"
            except ValueError as exc:
                return self.increment_count, (
                    f"{here}{exc}.\n\nChoose fewer devices, or count at another position.")
        return None, ""

    def _gateway_or_address_problem(self, count):
        """What is wrong with an address or gateway of the batch, and which way
        out there really is: (the field to change, the text). The text is ""
        when all are fine."""
        ticked, place = self.increment_checkbox_gateway.isChecked(), self.gateway_octet_combo.currentIndex()
        ipv4_place = self.ipv4_octet_combo.currentIndex()
        name, i, problem = self._first_misfit(count, ticked, place)
        if not problem:
            return None, ""
        field = self.ipv4_octet_combo if name == "IPv4" else self.ipv6_hextet_combo
        lower = "or choose fewer devices."
        if i == 0:
            field = self.ipv4_input if name == "IPv4" else self.ipv6_input
            way_out = f"Choose another {name} address."
        elif ticked and not self._first_misfit(count, False, place)[2]:
            field = self.increment_checkbox_gateway
            way_out = f"Untick Gateway under Several devices, so that all devices share one, {lower}"
        elif not self._first_misfit(count, True, ipv4_place)[2]:
            todo = [] if ticked else ["tick Gateway"]
            if self.ipv4_checkbox.isChecked() and place != ipv4_place:
                todo.append("count Gateway at the same position as IPv4")
            field = self.gateway_octet_combo if ticked else self.increment_checkbox_gateway
            way_out = f"Under Several devices, {' and '.join(todo)}, {lower}"
        else:
            way_out = f"Under Several devices, count {name} at another position, {lower}"
        return field, f"Device {i + 1} of {count}: {problem}\n\n{way_out}"

    def _first_misfit(self, count, gateway_ticked, gateway_place):
        """The first device whose address or gateway cannot be, with Gateway
        ticked or not and counted at this position: (IPv4 or IPv6, its number
        from 0, why). The last is "" when all are fine."""
        for name, increment, address, mask, gateway, counts, place in self._fixed_addresses():
            # The IPv6 gateway has no position of its own.
            gateway_at = gateway_place if name == "IPv4" else place
            # One that is its own gateway, such as a DHCP server, is meant so.
            own = increment(address, 0) == increment(gateway, 0)
            addresses, gateways = {}, {}
            for i in range(count):
                try:
                    ip = increment(address, i * counts, place)
                    via = increment(gateway, i * gateway_ticked, gateway_at)
                    problem = self._address_problem(ip, mask, via)
                except ValueError as exc:
                    problem = f"{exc}."
                if not problem and via and not own:
                    if ip == via:
                        problem = f"{ip} is also its gateway."
                    elif via in addresses:
                        problem = f"its gateway {via} is the address of device {addresses[via] + 1}."
                    elif ip in gateways:
                        problem = f"{ip} is the gateway of device {gateways[ip] + 1}."
                if problem:
                    return name, i, problem
                addresses.setdefault(ip, i)
                gateways.setdefault(via, i)
        return "", 0, ""

    def _address_problem(self, address, mask, gateway):
        """Why no device can have this address and gateway, "" when one can."""
        interface = ipaddress.ip_interface(f"{address}/{mask}")
        network = interface.network
        if not can_be_an_address(interface.ip):
            return f"{address} is no address for a device."
        if network.version == 4 and network.prefixlen < 31:
            for name, taken in (("network", network.network_address),
                                ("broadcast", network.broadcast_address)):
                if interface.ip == taken:
                    return f"{address} is the {name} address of {network}."
        if gateway and ipaddress.ip_address(gateway) not in network:
            return f"gateway {gateway} is not in the subnet of {address}/{mask}."
        return ""
