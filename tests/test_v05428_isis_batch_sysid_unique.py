"""v0.5.428 review follow-up: behavioural coverage for two spots the
mutation review found unguarded.

M8: AddDeviceDialog must treat a PRE-FILLED legacy default System ID
    (``0000.0000.0001``, e.g. an Edit pre-fill) with a short area as
    "auto": derive a per-device System ID instead of composing the old
    shared NET 49.0001.0000.0000.0001.00 (the collision v0.5.428 fixes).
    A System ID the operator TYPED is respected, even that value.

M9: DevicesTab.prompt_add_device's multi-device Add must give every
    device its own auto-assigned System ID / NET. The only previous
    guard was a source-text check, so disabling the re-derivation went
    unnoticed. This drives the real method with a stand-in dialog.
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
    str(Path(tempfile.gettempdir()) / f"netgen_v05428_isis_batch_{os.getpid()}.db"),
)

_ISIS_IDX = 32  # position of isis_config in AddDeviceDialog.get_values()


@pytest.fixture(scope="module")
def qapp():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication(sys.argv)


# ─── M8: pre-filled legacy default System ID ─────────────────────────


def _dialog(mode="add"):
    from widgets.add_device_dialog import AddDeviceDialog
    dlg = AddDeviceDialog(mode=mode)
    dlg.iface_input.setText("ens4np0")
    dlg.mac_input.setText("aa:bb:cc:dd:ee:01")
    dlg.ipv4_checkbox.setChecked(True)
    dlg.ipv4_input.setText("192.168.1.1")
    dlg.loopback_ipv4_input.setText("")
    dlg.isis_enable_checkbox.setChecked(True)
    dlg.isis_area_id_input.setText("49.0001")
    return dlg


@pytest.mark.parametrize("mode", ["add", "edit"])
def test_prefilled_legacy_default_system_id_is_auto_derived(qapp, mode):
    dlg = _dialog(mode)
    dlg.isis_system_id_input.setText("0000.0000.0001")  # pre-fill, not typed
    cfg = dlg.get_values()[_ISIS_IDX]
    assert cfg["system_id"] == "1921.6800.1001"
    assert cfg["area_id"] == "49.0001.1921.6800.1001.00"
    assert dlg.isis_system_id_auto is True
    dlg.deleteLater()


def test_typed_legacy_default_system_id_is_respected(qapp):
    from PyQt5.QtTest import QTest
    dlg = _dialog()
    dlg.isis_system_id_input.setEnabled(True)
    QTest.keyClicks(dlg.isis_system_id_input, "0000.0000.0001")
    cfg = dlg.get_values()[_ISIS_IDX]
    assert cfg["system_id"] == "0000.0000.0001"
    assert cfg["area_id"] == "49.0001.0000.0000.0001.00"
    assert dlg.isis_system_id_auto is False
    dlg.deleteLater()


# ─── M9: batch Add gives each device its own System ID ───────────────


def _values(isis_config, count=3):
    """A 37-tuple shaped like AddDeviceDialog.get_values()."""
    return (
        "dev", "ens4np0", "aa:bb:cc:dd:ee:01", "192.168.0.2", "",   # name..ipv6
        "24", "64", "0", "1500", "192.168.0.1", "",                  # masks..gw6
        True, True, False, False, False, False, count,              # incr_* + count
        None, None, None,                                           # ospf, bgp, dhcp
        0, 0, 0, 0, False, 0,                                       # indexes, dhcp pool
        True, 0, 0, "192.255.0.1", "",                              # loopback incr + ips
        dict(isis_config),
        0, 0, 0, 0,                                                 # vxlan indexes
    )


def _run_batch_add(isis_config, auto):
    from widgets.devices_tab import DevicesTab

    values = _values(isis_config)
    assert len(values) == 37

    class _Dialog:
        Accepted = 1
        isis_system_id_auto = auto

        def __init__(self, *a, **kw):
            pass

        def exec_(self):
            return self.Accepted

        def get_values(self):
            return values

        def get_vxlan_config(self):
            return None

        def chosen_ports(self):
            return ["TG 0 - ens4np0"]

    port_item = MagicMock()
    port_item.parent.return_value = MagicMock()
    tree = MagicMock()
    tree.selectedItems.return_value = [port_item]
    tree.itemWidget.return_value = None
    tree.indexOfTopLevelItem.return_value = 0
    tree.topLevelItemCount.return_value = 0

    tab = MagicMock()
    tab.main_window = SimpleNamespace(
        server_tree=tree, server_interfaces=[{"tg_id": "0"}], all_devices={},
    )
    tab.interface_to_device_map = {}
    tab._collect_existing_devices_for_collision.return_value = []
    for name in ("_increment_ipv4", "_increment_ipv6", "_increment_mac",
                 "_normalize_vxlan_config"):
        fn = getattr(DevicesTab, name)
        setattr(tab, name, (lambda f: lambda *a, **k: f(tab, *a, **k))(fn))

    with patch("widgets.devices_tab.AddDeviceDialog", _Dialog), \
         patch("widgets.devices_tab.QMessageBox"):
        DevicesTab.prompt_add_device(tab)

    devices = [d for lst in tab.main_window.all_devices.values() for d in lst]
    assert len(devices) == 3, devices
    return devices


_AUTO_CFG = {
    "area_id": "49.0001.1922.5500.0001.00", "system_id": "1922.5500.0001",
    "level": "Level-2", "interface": "ens4np0",
    "ipv4_enabled": True, "ipv6_enabled": False,
}


def test_batch_add_auto_system_id_is_unique_per_device():
    devices = _run_batch_add(_AUTO_CFG, auto=True)
    sids = [d["isis_config"]["system_id"] for d in devices]
    nets = [d["isis_config"]["area_id"] for d in devices]
    assert [d["Loopback IPv4"] for d in devices] == [
        "192.255.0.1", "192.255.0.2", "192.255.0.3"]
    assert sids == ["1922.5500.0001", "1922.5500.0002", "1922.5500.0003"]
    assert nets == ["49.0001.1922.5500.0001.00", "49.0001.1922.5500.0002.00",
                    "49.0001.1922.5500.0003.00"]


def test_batch_add_operator_system_id_is_left_alone():
    cfg = dict(_AUTO_CFG, area_id="49.0001.aaaa.bbbb.0001.00", system_id="aaaa.bbbb.0001")
    devices = _run_batch_add(cfg, auto=False)
    assert {d["isis_config"]["area_id"] for d in devices} == {"49.0001.aaaa.bbbb.0001.00"}
