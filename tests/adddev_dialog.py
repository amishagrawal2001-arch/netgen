"""The Add Device dialog in this process, for the tests.

    box = dialog(ipv6_checkbox=True, vlan_input="10")
    assert refused(box) == ""
"""
import os
from unittest import mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PyQt5")
from PyQt5.QtWidgets import (  # noqa: E402
    QApplication, QCheckBox, QComboBox, QMessageBox, QSpinBox)

from widgets.add_device_dialog import AddDeviceDialog  # noqa: E402

APP = QApplication.instance() or QApplication([])
PORT = "TG 0 - ens1f0np0"
NAMES = """
name iface mac ipv4 ipv6 ipv4_mask ipv6_mask vlan mtu ipv4_gateway ipv6_gateway
incr_mac incr_ipv4 incr_ipv6 incr_gateway incr_vlan incr_vxlan count ospf bgp dhcp
ipv4_octet ipv6_hextet mac_byte gateway_octet incr_dhcp_pool dhcp_pool_octet
incr_loopback loopback_octet loopback_hextet loopback_ipv4 loopback_ipv6 isis
vni_step vxlan_local_octet vxlan_remote_octet vxlan_udp_step
""".split()                     # the order of get_values()


def fill(box, **fields):
    """Set the fields in this order. A list is chosen by its text or index."""
    for name, value in fields.items():
        field = getattr(box, name)
        if isinstance(field, QCheckBox):
            field.setChecked(value)
        elif isinstance(field, QSpinBox):
            field.setValue(value)
        elif isinstance(field, QComboBox):
            index = value if isinstance(value, int) else field.findText(value)
            assert 0 <= index < field.count(), (name, value)
            field.setCurrentIndex(index)
        else:
            field.setText(value)
    return box


def dialog(mode="add", peers=None, **fields):
    return fill(AddDeviceDialog(None, PORT, mode=mode, existing_devices=peers), **fields)


def refused(box):
    """Click Add. -> the text of the message, "" when the dialog took it"""
    said = []
    with mock.patch.object(QMessageBox, "warning", lambda parent, title, text, *a: said.append(text)):
        box.validate_and_accept()
    assert bool(said) == (box.result() != box.Accepted)
    return "".join(said)


def values(box):
    """What the dialog hands over, by name"""
    got = box.get_values()
    assert len(got) == len(NAMES)
    return dict(zip(NAMES, got))


def shown(box, field):
    return getattr(box, field).isVisibleTo(box)
