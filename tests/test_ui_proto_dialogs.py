"""The windows for the protocols: they fit a small screen, and what they count
up for further neighbors and devices can be used."""
import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402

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
