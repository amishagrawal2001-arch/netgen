from PyQt5.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout,
                             QLineEdit, QComboBox, QCheckBox, QGroupBox, QDialogButtonBox,
                             QWidget, QMessageBox)
from PyQt5.QtGui import QIntValidator
import re
from utils.wide_form import WideForm


class AddIsisDialog(QDialog):
    def __init__(self, parent=None, device_name="", edit_mode=False, isis_config=None):
        super().__init__(parent)
        self.edit_mode = edit_mode
        self.isis_config = isis_config or {}
        title = f"Edit IS-IS Configuration - {device_name}" if edit_mode else f"Add IS-IS Configuration - {device_name}"
        self.setWindowTitle(title)
        self.setFixedWidth(420)     # as high as its rows need it
        self.device_name = device_name

        self.layout = QVBoxLayout()
        self.setup_isis_form()
        
        self.button_box = QDialogButtonBox()
        button_text = "Update IS-IS" if edit_mode else "Add IS-IS"
        self.ok_button = self.button_box.addButton(button_text, QDialogButtonBox.AcceptRole)
        self.cancel_button = self.button_box.addButton("Cancel", QDialogButtonBox.RejectRole)
        
        self.ok_button.clicked.connect(self.accept)
        self.cancel_button.clicked.connect(self.reject)
        
        self.layout.addWidget(self.button_box)
        self.setLayout(self.layout)

    def setup_isis_form(self):
        """Setup IS-IS configuration form."""
        form_widget = QWidget()
        layout = WideForm(form_widget)

        # v0.5.207: Address Families group — parity with the OSPF
        # v0.5.205 fix. Pre-fix `get_values()` emitted no
        # `ipv4_enabled`/`ipv6_enabled` at all, and the ISIS
        # table's fallback in `update_isis_table` (utils/
        # devices_tab_isis.py ~line 820) defaulted BOTH AFs to
        # True unconditionally when the keys were absent —
        # arguably WORSE than the OSPF pre-fix behavior, which
        # at least gated on device address presence. Result:
        # every ISIS Add produced two rows per device (v4 + v6)
        # regardless of what the user actually wanted; single-
        # stack devices got a phantom row for the AF they
        # couldn't run.
        # In edit mode the group is hidden — same shape as OSPF
        # v0.5.205: `prompt_edit_isis` scopes to one AF's fields
        # via the row's AF column, so exposing AF toggles here
        # would fight that flow.
        self._af_group = QGroupBox("Address Families")
        af_layout = QVBoxLayout(self._af_group)
        self.enable_ipv4_checkbox = QCheckBox("Enable IPv4")
        self.enable_ipv4_checkbox.setChecked(True)
        self.enable_ipv4_checkbox.setToolTip(
            "Configure IS-IS to advertise this device's IPv4 topology."
        )
        self.enable_ipv6_checkbox = QCheckBox("Enable IPv6")
        self.enable_ipv6_checkbox.setChecked(True)
        self.enable_ipv6_checkbox.setToolTip(
            "Configure IS-IS to advertise this device's IPv6 topology (multi-topology)."
        )
        af_layout.addWidget(self.enable_ipv4_checkbox)
        af_layout.addWidget(self.enable_ipv6_checkbox)
        self.layout.addWidget(self._af_group)
        if self.edit_mode:
            self._af_group.hide()

        # Area ID (Network Entity Title)
        area_id_default = self.isis_config.get("area_id", "49.0001.0000.0000.0001.00")
        self.area_id_input = QLineEdit(area_id_default)
        self.area_id_input.setPlaceholderText("e.g., 49.0001.0000.0000.0001.00")
        layout.addRow("Area ID (NET):", self.area_id_input)

        # System ID
        system_id_default = self.isis_config.get("system_id", "0000.0000.0001")
        self.system_id_input = QLineEdit(system_id_default)
        self.system_id_input.setPlaceholderText("e.g., 0000.0000.0001")
        self.system_id_input.setToolTip(
            "Editing the System ID rewrites the System ID part of the NET "
            "(the NET is what FRR runs)."
        )
        # v0.5.428: only an operator edit of the System ID may rewrite
        # an existing full NET (textEdited is not fired by setText).
        self._system_id_user_edited = False
        self.system_id_input.textEdited.connect(self._on_system_id_edited)
        layout.addRow("System ID:", self.system_id_input)

        # Level
        self.level_combo = QComboBox()
        self.level_combo.addItems(["Level-1", "Level-2", "Level-1-2"])
        level_default = self.isis_config.get("level", "Level-2")
        if level_default in ["Level-1", "Level-2", "Level-1-2"]:
            self.level_combo.setCurrentText(level_default)
        layout.addRow("Level:", self.level_combo)

        # The neighbor's interface must be of the same type.
        self.network_type_combo = QComboBox()
        self.network_type_combo.addItem("Point-to-point", "point-to-point")
        self.network_type_combo.addItem("Broadcast (LAN)", "broadcast")
        self.network_type_combo.setCurrentIndex(max(0, self.network_type_combo.findData(
            self.isis_config.get("network_type"))))
        self.network_type_combo.setToolTip(
            "As on the router's interface: with different types there is no adjacency.")
        layout.addRow("Network Type:", self.network_type_combo)

        # Additional IS-IS options
        options_group = QGroupBox("Additional Options")
        options_layout = WideForm(options_group)
        
        # Hello interval
        hello_interval_default = self.isis_config.get("hello_interval", "10")
        self.hello_interval_input = QLineEdit(hello_interval_default)
        self.hello_interval_input.setValidator(QIntValidator(1, 65535))
        self.hello_interval_input.setPlaceholderText("seconds")
        options_layout.addRow("Hello Interval:", self.hello_interval_input)
        
        # Hello multiplier
        hello_multiplier_default = self.isis_config.get("hello_multiplier", "3")
        self.hello_multiplier_input = QLineEdit(hello_multiplier_default)
        self.hello_multiplier_input.setValidator(QIntValidator(1, 100))
        options_layout.addRow("Hello Multiplier:", self.hello_multiplier_input)
        
        # Metric
        metric_default = self.isis_config.get("metric", "10")
        self.metric_input = QLineEdit(metric_default)
        self.metric_input.setValidator(QIntValidator(1, 16777215))
        options_layout.addRow("Interface Metric:", self.metric_input)
        
        # Interface (read-only, based on device VLAN)
        interface_default = self.isis_config.get("interface", self._get_device_interface())
        self.interface_input = QLineEdit(interface_default)
        self.interface_input.setReadOnly(True)
        self.interface_input.setStyleSheet("background-color: #f0f0f0;")
        options_layout.addRow("Interface:", self.interface_input)
        
        layout.addRow(options_group)
        
        self.layout.addWidget(form_widget)

    def get_values(self):
        """Get IS-IS configuration values.

        v0.5.207: emit `ipv4_enabled`/`ipv6_enabled` from the
        Address Families group in Add mode. In Edit mode the
        group is hidden and both keys are omitted so the merge
        in `_update_device_protocol` preserves whatever was
        stored — same shape as OSPF v0.5.205.
        """
        area_id, system_id = self._resolve_net(
            self.area_id_input.text().strip(),
            self.system_id_input.text().strip(),
        )
        values = {
            "area_id": area_id,
            "system_id": system_id,
            "level": self.level_combo.currentText(),
            "network_type": self.network_type_combo.currentData(),
            "hello_interval": self.hello_interval_input.text().strip(),
            "hello_multiplier": self.hello_multiplier_input.text().strip(),
            "metric": self.metric_input.text().strip(),
            "interface": self.interface_input.text().strip(),
        }
        if not self.edit_mode:
            values["ipv4_enabled"] = self.enable_ipv4_checkbox.isChecked()
            values["ipv6_enabled"] = self.enable_ipv6_checkbox.isChecked()
        return values

    def _on_system_id_edited(self, _text=""):
        self._system_id_user_edited = True

    def _resolve_net(self, area_id, system_id):
        """v0.5.428: make the System ID reach FRR.

        Pre-fix `system_id` was sent alongside an unchanged NET, and
        the server only runs `net <area_id>`, so System ID edits never
        took effect.
          * Full NET: kept as-is unless the operator typed a different
            System ID, in which case the NET's System ID part is
            replaced. The returned system_id is the NET's own.
          * Short AFI.Area + valid System ID: composed into a full NET.
        """
        from utils.isis_net import (
            is_valid_system_id, replace_net_system_id, system_id_from_net,
            validate_isis_net,
        )
        if validate_isis_net(area_id) is None:
            net_sid = system_id_from_net(area_id) or ""
            if (self._system_id_user_edited and is_valid_system_id(system_id)
                    and system_id.upper() != net_sid.upper()):
                area_id = replace_net_system_id(area_id, system_id) or area_id
            return area_id, system_id_from_net(area_id) or system_id
        composed = replace_net_system_id(area_id, system_id)
        if composed:
            return composed, system_id
        return area_id, system_id

    def accept(self):
        """Validate and accept the dialog."""
        if not self._validate():
            return
        super().accept()

    def _validate(self):
        """Validate IS-IS configuration."""
        # v0.5.207: parity with OSPF v0.5.205 — at least one AF
        # must be enabled when adding. A zero-AF ISIS config
        # never renders a row and Apply is a silent no-op,
        # which just looks broken from the operator's side.
        if not self.edit_mode:
            if not (self.enable_ipv4_checkbox.isChecked() or
                    self.enable_ipv6_checkbox.isChecked()):
                QMessageBox.warning(
                    self, "No Address Family Selected",
                    "Select at least one address family "
                    "(IPv4 and/or IPv6) to enable IS-IS for."
                )
                return False

        # Validate Area ID (NET) format
        area_id = self.area_id_input.text().strip()
        system_id = self.system_id_input.text().strip()
        if area_id:
            # NET format: XX.XXXX.XXXX.XXXX.XXXX.XX (13 octets)
            # v0.5.428: a short AFI.Area (e.g. 49.0001) is also accepted;
            # it is combined with the System ID into the NET.
            from utils.isis_net import is_short_area_form, validate_isis_net
            is_short_area = (
                is_short_area_form(area_id)
                and validate_isis_net(area_id, allow_short_area=True) is None
            )
            if not is_short_area and not re.match(r'^[0-9A-Fa-f]{2}(\.[0-9A-Fa-f]{4}){4}\.[0-9A-Fa-f]{2}$', area_id):
                QMessageBox.warning(self, "Invalid Area ID", "Area ID (NET) must be in format XX.XXXX.XXXX.XXXX.XXXX.XX, or a short area such as 49.0001 together with a System ID")
                return False
            if is_short_area and not re.match(r'^[0-9A-Fa-f]{4}(\.[0-9A-Fa-f]{4}){2}$', system_id):
                QMessageBox.warning(self, "Missing System ID", "A short Area ID needs a System ID (XXXX.XXXX.XXXX) to build the NET")
                return False

        # Validate System ID format
        if system_id:
            # System ID format: XXXX.XXXX.XXXX (6 octets)
            if not re.match(r'^[0-9A-Fa-f]{4}(\.[0-9A-Fa-f]{4}){2}$', system_id):
                QMessageBox.warning(self, "Invalid System ID", "System ID must be in format XXXX.XXXX.XXXX")
                return False

        # Validate numeric fields
        try:
            hello_interval = int(self.hello_interval_input.text() or "10")
            hello_multiplier = int(self.hello_multiplier_input.text() or "3")
            metric = int(self.metric_input.text() or "10")
            
            if hello_interval <= 0 or hello_multiplier <= 0 or metric <= 0:
                raise ValueError("Values must be positive")
        except Exception as e:
            QMessageBox.warning(self, "Invalid Values", f"Invalid numeric values: {e}")
            return False

        return True
    
    def _get_device_interface(self):
        """Get the device interface based on device data."""
        # Try to get the interface from the current ISIS config first
        if self.isis_config and "interface" in self.isis_config:
            return self.isis_config["interface"]
        
        # If not available, return empty string (will be set by the calling code)
        return ""
