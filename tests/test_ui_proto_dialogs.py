"""The windows for the protocols: they fit a small screen, and what they count
up for further neighbors and devices can be used."""
import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402
from tests.test_ui_devdialogs_add_device import run as run_add  # noqa: E402

# 1280x720 less the menu bar and the title of the window
ROOM = 720 - 25 - 28


def test_the_buttons_of_each_protocol_window_can_be_reached():
    out = run_client(f'''
from widgets.add_bgp_dialog import AddBgpDialog
from widgets.add_ospf_dialog import AddOspfDialog
from widgets.add_isis_dialog import AddIsisDialog
from widgets.add_vxlan_dialog import AddVxlanDialog
from utils.devices_tab_dhcp import DHCPPoolDialog
from PyQt5.QtWidgets import QDialogButtonBox, QLineEdit
def look(box):
    box.show(); pump(.1); box.resize(box.width(), min(box.height(), {ROOM})); pump(.1)
    buttons = box.findChild(QDialogButtonBox)
    say(**{{type(box).__name__: dict(
        high=box.height(), end=buttons.mapTo(box, buttons.rect().bottomLeft()).y(),
        rows=min(f.height() - f.minimumSizeHint().height() for f in box.findChildren(QLineEdit)
                 if f.isVisible() and f.objectName() != "qt_spinbox_lineedit"))}})
    box.close()
for kind in (AddBgpDialog, AddOspfDialog, AddIsisDialog, AddVxlanDialog):
    look(kind(w, "device1"))
look(DHCPPoolDialog(w))
''')
    for name in ("AddBgpDialog", "AddOspfDialog", "AddIsisDialog", "AddVxlanDialog", "DHCPPoolDialog"):
        assert out[name]["high"] <= ROOM and out[name]["end"] < out[name]["high"], (name, out[name])
        assert out[name]["rows"] >= 0, (name, "its fields are squeezed", out[name])


def test_neighbors_count_on_after_254():
    out = run_client('''
from widgets.add_bgp_dialog import AddBgpDialog
box = AddBgpDialog(w, "device1", gateway_ipv4="10.0.0.253", gateway_ipv6="2001:db8::ffff")
box.ipv6_enabled.setChecked(True)
for name, count in (("ipv4", 4), ("ipv6", 2)):
    getattr(box, name + "_increment_checkbox").setChecked(True)
    getattr(box, name + "_increment_count").setValue(count)
def got():
    values = box.get_values(); return values["bgp_neighbor_ipv4"], values["bgp_neighbor_ipv6"]
say(last=got())
box.ipv4_octet_combo.setCurrentText("3rd Octet"); box.ipv6_segment_combo.setCurrentText("4th Segment")
say(third=got())
box.ipv4_octet_combo.setCurrentText("1st Octet"); box.bgp_neighbor_ipv4_input.setText("223.0.0.1")
box.show(); box.accept()
say(open=box.isVisible(), said=[b[2] for b in BOXES])
box.ipv4_increment_count.setValue(1); box.accept()
say(taken=not box.isVisible())
''')
    assert out["last"] == ["10.0.0.253,10.0.0.254,10.0.0.255,10.0.1.0", "2001:db8::ffff,2001:db8::1:0"]
    assert out["third"] == ["10.0.0.253,10.0.1.253,10.0.2.253,10.0.3.253", "2001:db8::ffff,2001:db8:0:1::ffff"]
    assert out["open"] and "224.0.0.1" in out["said"][0] and "lower Count" in out["said"][0] and out["taken"]


def test_each_dhcp_server_of_a_batch_has_the_pool_of_its_own_network():
    out = run_add("""
    def three(**fields):
        w.all_devices.clear()
        def choose(dialog):
            dialog.template_combo.setCurrentIndex(dialog.template_combo.findData("dhcp_server"))
            dialog.increment_count.setValue(3)
            for name, value in fields.items():
                getattr(dialog, name).setText(value)
            dialog.ok_button.click()
        add(choose)
        return [[d["IPv4"], *(d["dhcp_config"][k] for k in ("pool_start", "pool_end", "pool_range", "gateway",
                 "gateway_route", "relay_return_hop"))] for d in devices()]
    say(own=three(), relay=three(dhcp_pool_start_input="10.9.0.10", dhcp_pool_end_input="10.9.0.20",
        dhcp_gateway_route_input="10.9.0.0/24", dhcp_relay_return_hop_input="172.16.30.7"))
    """)
    assert out["own"] == [[f"172.16.{n}.1", f"172.16.{n}.10", f"172.16.{n}.200", f"172.16.{n}.10-172.16.{n}.200",
                           f"172.16.{n}.1", f"172.16.{n}.0/24", ""] for n in (30, 31, 32)]
    # The clients behind a relay are where they are
    assert out["relay"] == [[f"172.16.{n}.1", "10.9.0.10", "10.9.0.20", "10.9.0.10-10.9.0.20", f"172.16.{n}.1",
                             "10.9.0.0/24", f"172.16.{n}.7"] for n in (30, 31, 32)]


def test_what_moves_with_the_network():
    from utils.devices_tab_dhcp import move_dhcp_pools
    first = {"mode": "server", "ipv6_prefix": "64", "lease_time": "3600", "ipv6_pool_start": "2001:db8::100",
             "ipv6_gateway_route": ["2001:db8::/64", "2001:db8:f::/48"], "gateway_route": "10.0.0.0/8",
             "pool_start": "10.0.0.10", "ipv4_enabled": True}
    moves = [("10.0.0.1/24", "10.0.1.1/24"), ("2001:db8::1/64", "2001:db8:0:1::1/64")]
    assert move_dhcp_pools(first, moves) == {
        **first, "ipv6_pool_start": "2001:db8:0:1::100", "pool_start": "10.0.1.10",
        "ipv6_gateway_route": ["2001:db8:0:1::/64", "2001:db8:f::/48"]}
    # Further devices of the same network, and a device without an address
    assert move_dhcp_pools(first, [("10.0.0.1/24", "10.0.0.2/24"), ("/64", "/64")]) == first


def test_the_vxlan_port_counts_only_when_asked():
    out = run_add("""
    def three(step=None):
        w.all_devices.clear()
        def choose(dialog):
            dialog.template_combo.setCurrentIndex(dialog.template_combo.findData("vxlan_vtep"))
            dialog.increment_count.setValue(3); dialog.increment_checkbox_vxlan.setChecked(True)
            if step:
                dialog.vxlan_udp_increment_combo.setCurrentText(step)
            dialog.ok_button.click()
        add(choose)
        return [[t["vni"], t["udp_port"]] for d in devices() for t in d["vxlan_config"]["tunnels"]]
    say(same=three(), up=three("UDP port +10"))
    """)
    assert out["same"] == [[10000, 4789], [10001, 4789], [10002, 4789]]
    assert out["up"] == [[10000, 4789], [10001, 4799], [10002, 4809]]
