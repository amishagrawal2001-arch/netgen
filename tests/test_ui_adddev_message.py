"""Add Device: a message about a value leads to its field."""
import pytest

from tests.adddev_dialog import APP, dialog, refused

from PyQt5.QtCore import QPoint  # noqa: E402
from PyQt5.QtWidgets import QApplication, QLineEdit  # noqa: E402

BGP, VXLAN = dict(bgp_enable_checkbox=True), dict(vxlan_enable_checkbox=True)
SERVER = dict(dhcp_enable_checkbox=True)
SERVER6 = dict(dhcp_enable_checkbox=True, dhcp_ipv4_enabled_checkbox=False, dhcp_ipv6_enabled_checkbox=True)
PEERS = [{"device_id": "x", "device_name": "other", "interface": "TG 0 - ens1f0np0", "vlan": "12",
          "loopback_ipv4": "192.0.2.9", "ipv4_address": "192.168.0.77"}]


@pytest.mark.parametrize("field, wrong", [
    ("device_name_input", dict(device_name_input="no spaces")),
    ("iface_input", dict(iface_input="")),
    ("mac_input", dict(mac_input="02:00")),
    ("vlan_input", dict(vlan_input="5000")),
    ("mtu_input", dict(mtu_input="20")),
    ("ipv4_input", dict(ipv4_input="10.0.0")),
    ("ipv4_mask_input", dict(ipv4_mask_input="40")),
    ("ipv4_gateway_input", dict(ipv4_gateway_input="10.9.9.9")),
    ("ipv6_input", dict(ipv6_checkbox=True, ipv6_input="2001:db8")),
    ("bgp_local_as_input", dict(BGP, bgp_local_as_input="0")),
    ("bgp_remote_as_input", dict(BGP, bgp_type_combo=1, bgp_remote_as_input="")),
    ("ospf_area_id_input", dict(ospf_enable_checkbox=True, ospf_area_id_input="here")),
    ("isis_area_id_input", dict(isis_enable_checkbox=True, isis_area_id_input="here")),
    ("vxlan_vni_input", dict(VXLAN, vxlan_vni_input="0")),
    ("vxlan_remote_input", dict(VXLAN, vxlan_remote_input="there")),
    ("dhcp_pool_end_input", dict(SERVER, dhcp_pool_end_input="")),
    ("dhcp_lease_time_input", dict(SERVER, dhcp_lease_time_input="5")),
    ("dhcp_pool_router_input", dict(SERVER, dhcp_pool_router_input="router")),
    ("dhcp6_pool_start_input", dict(SERVER6, dhcp6_pool_start_input="first")),
    ("dhcp6_server_ip_input", dict(SERVER6, dhcp6_server_ip_input="server")),
    ("dhcp_ipv4_enabled_checkbox", dict(SERVER, dhcp_ipv4_enabled_checkbox=False)),
    ("ipv4_checkbox", dict(ipv4_checkbox=False, ospf_enable_checkbox=True)),
    ("bgp_toggle_ipv4", dict(BGP, bgp_toggle_ipv4=False)),
    ("ospf_toggle_ipv6", dict(ipv4_checkbox=False, ipv6_checkbox=True, ospf_enable_checkbox=True,
                              ospf_toggle_ipv6=False)),
    ("vlan_input", dict(vlan_input="12")),
    ("loopback_ipv4_input", dict(loopback_ipv4_input="192.0.2.9")),
    ("vlan_input", dict(increment_count=5, vlan_input="4092")),
    ("increment_checkbox_vlan", dict(increment_count=5, increment_checkbox_vlan=False)),
    ("increment_checkbox_vxlan", dict(VXLAN, increment_count=5)),
])
def test_the_field_is_ready_for_the_next_try(field, wrong):
    box = dialog(peers=PEERS, vlan_input="3", increment_count=1)
    box.resize(800, 500)
    box.show()
    from tests.adddev_dialog import fill
    fill(box, **wrong)
    QApplication.setActiveWindow(box)
    APP.processEvents()
    assert refused(box)
    APP.processEvents()
    wanted = getattr(box, field)
    assert box.focusWidget() is wanted
    if isinstance(wanted, QLineEdit):
        assert wanted.selectedText() == wanted.text()
    at = wanted.mapTo(box.scroll_area.viewport(), QPoint(0, 0)).y()
    assert 0 <= at and at + wanted.height() <= box.scroll_area.viewport().height()
    box.close()
