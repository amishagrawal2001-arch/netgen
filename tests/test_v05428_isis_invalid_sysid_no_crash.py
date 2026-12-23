"""v0.5.428 review follow-up: an invalid IS-IS System ID typed in the
Add / Edit Device dialog must not crash the client.

Pre-fix the System ID check lived only in ``AddDeviceDialog.get_values()``
(``return None`` after a QMessageBox). ``validate_and_accept()`` did not
check it, so the dialog had already been ACCEPTED when ``get_values()``
ran, and both callers (``DevicesTab.prompt_add_device`` /
``prompt_edit_device``) unpacked the result without a None check:
``TypeError: cannot unpack non-iterable NoneType object`` inside a Qt
slot. With no ``sys.excepthook`` installed PyQt5 5.15 calls qFatal and
the whole client aborts (exit 134), losing the operator's input.

Fix locked in here:
  * ``validate_and_accept()`` checks the IS-IS NET / System ID and keeps
    the dialog open (no ``accept()``) with the reason.
  * The callers return early when ``get_values()`` returns None (it
    still does for the OSPF-area and NET checks), instead of raising.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

os.environ.setdefault(
    "NETGEN_DB_PATH",
    str(Path(tempfile.gettempdir()) / f"netgen_v05428_isis_sysid_{os.getpid()}.db"),
)


@pytest.fixture(scope="module")
def qapp():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication(sys.argv)


def _type_into(line_edit, text):
    """Simulate the operator typing (emits textEdited, unlike setText)."""
    from PyQt5.QtTest import QTest
    line_edit.setEnabled(True)
    line_edit.selectAll()
    QTest.keyClicks(line_edit, text)


def _isis_dialog(mode="add"):
    from widgets.add_device_dialog import AddDeviceDialog
    dlg = AddDeviceDialog(mode=mode)
    dlg.device_name_input.setText("dev1")
    dlg.iface_input.setText("ens4np0")
    dlg.mac_input.setText("aa:bb:cc:dd:ee:01")
    dlg.ipv4_checkbox.setChecked(True)
    dlg.ipv4_input.setText("192.168.1.2")
    dlg.ipv4_mask_input.setText("24")
    dlg.ipv4_gateway_input.setText("192.168.1.1")
    dlg.isis_enable_checkbox.setChecked(True)
    return dlg


def _validate(dlg):
    """Run validate_and_accept(); return (accepted, warning titles)."""
    accepted = []
    with patch.object(dlg, "accept", side_effect=lambda: accepted.append(True)), \
         patch("widgets.add_device_dialog.QMessageBox") as box:
        dlg.validate_and_accept()
    titles = [c.args[1] for c in box.warning.call_args_list if len(c.args) > 1]
    return bool(accepted), titles


@pytest.mark.parametrize("bad", ["192.168.1.1", "1921.6800", "zzzz.0000.0001"])
@pytest.mark.parametrize("mode", ["add", "edit"])
def test_invalid_typed_system_id_keeps_dialog_open(qapp, mode, bad):
    dlg = _isis_dialog(mode)
    _type_into(dlg.isis_system_id_input, bad)
    accepted, titles = _validate(dlg)
    assert not accepted, "dialog was accepted with an invalid System ID"
    assert "Invalid ISIS System ID" in titles
    dlg.deleteLater()


def test_invalid_area_id_keeps_dialog_open(qapp):
    """Same gap for the NET field: get_values() bailed out after accept."""
    dlg = _isis_dialog()
    dlg.isis_area_id_input.setText("49.zz01")
    accepted, titles = _validate(dlg)
    assert not accepted
    assert "Invalid ISIS Area ID / NET" in titles
    dlg.deleteLater()


def test_valid_isis_input_is_still_accepted(qapp):
    dlg = _isis_dialog()
    _type_into(dlg.isis_system_id_input, "1921.6800.1002")
    accepted, titles = _validate(dlg)
    assert accepted, titles
    dlg.deleteLater()


def test_untouched_stale_system_id_prefill_does_not_block(qapp):
    """An Edit pre-fill (setText, not typed) holding a legacy invalid
    System ID is ignored by get_values(); it must not block Save."""
    dlg = _isis_dialog("edit")
    dlg.isis_area_id_input.setText("49.0001.0000.0000.0001.00")
    dlg.isis_system_id_input.setText("legacy")
    accepted, titles = _validate(dlg)
    assert accepted, titles
    dlg.deleteLater()


# ─── Callers: get_values() returning None must not raise ─────────────


class _NoneDialog:
    """Stand-in AddDeviceDialog that is accepted but whose get_values()
    bails out (as the real one does after an OSPF/NET warning)."""
    Accepted = 1

    def __init__(self, *a, **kw):
        pass

    def exec_(self):
        return self.Accepted

    def get_values(self):
        return None


def test_prompt_add_device_returns_when_get_values_is_none():
    from widgets.devices_tab import DevicesTab

    port_item = MagicMock()
    port_item.parent.return_value = MagicMock()
    port_item.text.return_value = "ens4np0"
    tree = MagicMock()
    tree.selectedItems.return_value = [port_item]
    tree.itemWidget.return_value = None
    tree.indexOfTopLevelItem.return_value = 0

    tab = MagicMock()
    tab.main_window = SimpleNamespace(
        server_tree=tree, server_interfaces=[{"tg_id": "0"}], all_devices={},
    )
    tab._collect_existing_devices_for_collision.return_value = []

    with patch("widgets.devices_tab.AddDeviceDialog", _NoneDialog), \
         patch("widgets.devices_tab.QMessageBox"):
        assert DevicesTab.prompt_add_device(tab) is None
    assert tab.main_window.all_devices == {}


def test_prompt_edit_device_returns_when_get_values_is_none():
    from widgets.devices_tab import DevicesTab
    from PyQt5.QtCore import Qt

    name_item = MagicMock()
    name_item.text.return_value = "dev1"
    name_item.data.side_effect = lambda role: "id-1" if role == Qt.UserRole else None
    sel = MagicMock()
    sel.row.return_value = 0

    tab = MagicMock()
    tab.COL = {"Device Name": 0}
    tab.devices_table.selectedItems.return_value = [sel]
    tab.devices_table.item.return_value = name_item
    tab.devices_table.rowCount.return_value = 1
    tab.get_device_info_by_name.return_value = {
        "Device Name": "dev1", "device_id": "id-1", "Interface": "ens4np0",
        "MAC Address": "aa:bb:cc:dd:ee:01", "VLAN": "0", "IPv4": "192.168.1.2",
        "IPv6": "", "protocols": ["IS-IS"],
        "isis_config": {"area_id": "49.0001.1921.6800.1002.00",
                        "system_id": "1921.6800.1002"},
    }
    tab._collect_existing_devices_for_collision.return_value = []

    dialog = MagicMock()
    dialog.exec_.return_value = dialog.Accepted
    dialog.get_values.return_value = None

    with patch("widgets.devices_tab.AddDeviceDialog", return_value=dialog), \
         patch("widgets.devices_tab.QMessageBox"):
        assert DevicesTab.prompt_edit_device(tab) is None
    dialog.get_values.assert_called_once()
    tab._update_device_protocol.assert_not_called()
