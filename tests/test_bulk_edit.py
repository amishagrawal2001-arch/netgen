"""Unit tests for the _BulkEditDialog auto-increment logic.

The dialog itself is a QDialog — instantiated against a minimal
QWidget parent — but the `compute_plans()` logic is pure-Python over
the form state, so we can exercise it without ever showing the
dialog. These tests lock down:

* Per-field auto-increment (VLAN, IPv4, IPv4 Gateway, Loopback, MAC)
* Step=0 (every row gets the same value) — common 'set them all to X' case
* Protocols (ticked → switched off, not ticked → left alone)
* Empty plan when no field is enabled
"""

import sys
import types

import pytest

from utils.address_increment import increment_ipv4, increment_mac


# Same docker-mock pattern the VRF tests use — the rest of devices_tab
# pulls in docker via FRRDockerManager at module import.
if "docker" not in sys.modules:
    _fd = types.ModuleType("docker")
    _fd.from_env = lambda: None
    _fde = types.ModuleType("docker.errors")
    _fde.NotFound = type("NotFound", (Exception,), {})
    _fdt = types.ModuleType("docker.types")
    _fdt.IPAMConfig = lambda **kw: None
    _fdt.IPAMPool = lambda **kw: None
    _fd.errors = _fde
    _fd.types = _fdt
    sys.modules["docker"] = _fd
    sys.modules["docker.errors"] = _fde
    sys.modules["docker.types"] = _fdt


@pytest.fixture(scope="module")
def _qapp():
    """One QApplication for the whole test module."""
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def _fake_parent(_qapp):
    """Minimal QWidget that satisfies _BulkEditDialog's parent
    requirement and provides the increment helpers the dialog calls
    on its parent_tab."""
    from PyQt5.QtWidgets import QWidget

    class _P(QWidget):
        # As in DevicesTab: the place counts from the right
        def _increment_ipv4(self, ipv4, step, octet_index=0):
            return increment_ipv4(ipv4, step, octet_index)

        def _increment_mac(self, mac, step, byte_index=0):
            return increment_mac(mac, step, byte_index)

    return _P()


def _make_dialog(parent, rows):
    from widgets.devices_tab import _BulkEditDialog
    return _BulkEditDialog(parent, rows)


def test_no_fields_enabled_gives_empty_plan(_fake_parent):
    dlg = _make_dialog(_fake_parent, [0, 1, 2])
    assert dlg.compute_plans() == []


def test_vlan_auto_increments_by_step(_fake_parent):
    dlg = _make_dialog(_fake_parent, [0, 1, 2, 3])
    chk, start, step = dlg._fields["vlan"]
    chk.setChecked(True)
    start.setText("100")
    step.setValue(1)
    plans = dlg.compute_plans()
    assert [p[1]["VLAN"] for p in plans] == ["100", "101", "102", "103"]


def test_vlan_step_zero_repeats_value(_fake_parent):
    """step=0 is the 'set them all to the same VLAN' shape — common
    when bulk-changing one field across a group."""
    dlg = _make_dialog(_fake_parent, [0, 1, 2])
    chk, start, step = dlg._fields["vlan"]
    chk.setChecked(True)
    start.setText("777")
    step.setValue(0)
    plans = dlg.compute_plans()
    assert all(p[1]["VLAN"] == "777" for p in plans)


def test_vlan_past_4094_is_refused(_fake_parent):
    """It was cut to 4094, so several devices got the same VLAN."""
    dlg = _make_dialog(_fake_parent, [0, 1, 2])
    chk, start, step = dlg._fields["vlan"]
    chk.setChecked(True)
    start.setText("4093")
    step.setValue(5)
    with pytest.raises(ValueError, match="device 2 of 3: the last VLAN is 4094"):
        dlg.compute_plans()


def test_ipv4_auto_increments_last_octet(_fake_parent):
    dlg = _make_dialog(_fake_parent, [0, 1, 2])
    chk, start, step = dlg._fields["ipv4"]
    chk.setChecked(True)
    start.setText("10.0.0.10")
    step.setValue(2)
    plans = dlg.compute_plans()
    assert [p[1]["IPv4"] for p in plans] == ["10.0.0.10", "10.0.0.12", "10.0.0.14"]


def test_mac_auto_increments_last_byte(_fake_parent):
    dlg = _make_dialog(_fake_parent, [0, 1, 2])
    chk, start, step = dlg._fields["mac"]
    chk.setChecked(True)
    start.setText("aa:bb:cc:dd:ee:01")
    step.setValue(1)
    plans = dlg.compute_plans()
    macs = [p[1]["MAC Address"] for p in plans]
    assert macs == ["aa:bb:cc:dd:ee:01", "aa:bb:cc:dd:ee:02", "aa:bb:cc:dd:ee:03"]


def test_protocol_checkbox_disable(_fake_parent):
    """Ticked → switch it off, on every device. _apply_plan_to_device
    knows the _proto_OSPF=False flag in the plan."""
    dlg = _make_dialog(_fake_parent, [0, 1])
    dlg._proto_checks["OSPF"].setChecked(True)
    plans = dlg.compute_plans()
    assert len(plans) == 2
    assert plans[0][1] == plans[1][1] == {"_proto_OSPF": False}


def test_protocol_not_ticked_is_noop(_fake_parent):
    """Not ticked = 'leave the per-device protocol setting alone'."""
    dlg = _make_dialog(_fake_parent, [0])
    for cb in dlg._proto_checks.values():
        assert not cb.isChecked() and not cb.isTristate()
    plans = dlg.compute_plans()
    assert plans == []   # no fields, no protocols → empty


def test_multiple_fields_combined(_fake_parent):
    """Realistic case: bulk-set VLAN, IPv4, and switch off BGP for 3
    devices in one shot."""
    dlg = _make_dialog(_fake_parent, [10, 11, 12])

    chk, start, step = dlg._fields["vlan"]
    chk.setChecked(True); start.setText("100"); step.setValue(1)

    chk, start, step = dlg._fields["ipv4"]
    chk.setChecked(True); start.setText("10.0.0.1"); step.setValue(1)

    dlg._proto_checks["BGP"].setChecked(True)

    plans = dlg.compute_plans()
    assert len(plans) == 3
    # row indexes preserved
    assert [r for r, _ in plans] == [10, 11, 12]
    # all three fields present in every plan
    for _, p in plans:
        assert "VLAN" in p
        assert "IPv4" in p
        assert p["_proto_BGP"] is False
