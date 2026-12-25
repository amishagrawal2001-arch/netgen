"""Add Device: where things are, what is shown, and what the texts say."""
import re

import pytest

from tests.adddev_dialog import APP, dialog, fill, shown

from PyQt5.QtCore import QPoint, QPointF, Qt  # noqa: E402
from PyQt5.QtGui import QWheelEvent  # noqa: E402
from PyQt5.QtWidgets import QApplication, QCheckBox, QComboBox, QLabel, QLineEdit  # noqa: E402

PROTOCOLS = ("bgp", "ospf", "isis", "dhcp", "rocev2", "vxlan")
EVERYTHING = {f"{name}_enable_checkbox": True for name in PROTOCOLS}


def sections(box):
    return [name for name in PROTOCOLS if shown(box, f"{name}_config_widget")]


def on_screen(box, *size):
    box.resize(*size)
    box.show()
    for _ in range(5):
        APP.processEvents()
    return box


def place(box, widget):
    at = widget.mapTo(box.scroll_content, QPoint(0, 0))
    return at.x(), at.y()


def test_each_ticked_protocol_has_its_own_section():
    box = dialog()
    assert sections(box) == []
    fill(box, vxlan_enable_checkbox=True, ospf_enable_checkbox=True, bgp_enable_checkbox=True)
    assert sections(box) == ["bgp", "ospf", "vxlan"]
    on_screen(box, 1000, 700)
    heights = [place(box, getattr(box, f"{name}_config_widget"))[1] for name in sections(box)]
    assert heights == sorted(heights) and len(set(heights)) == 3
    fill(box, ospf_enable_checkbox=False)
    assert sections(box) == ["bgp", "vxlan"]


def test_a_protocol_that_is_ticked_comes_into_view():
    box = on_screen(dialog(bgp_enable_checkbox=True, ospf_enable_checkbox=True), 800, 500)
    box.vxlan_enable_checkbox.click()
    from PyQt5.QtTest import QTest
    QTest.qWait(150)
    top = box.vxlan_vni_input.mapTo(box.scroll_area.viewport(), QPoint(0, 0)).y()
    assert 0 <= top < box.scroll_area.viewport().height()
    box.close()


def test_the_size_needs_no_scrolling_to_the_side():
    small = on_screen(dialog(**EVERYTHING, ipv6_checkbox=True, increment_count=5,
                             dhcp_ipv6_enabled_checkbox=True), 800, 500)
    assert small.scroll_area.horizontalScrollBar().maximum() == 0
    plain = on_screen(dialog(), 1000, 730)
    assert plain.scroll_area.verticalScrollBar().maximum() == 0
    small.close()
    plain.close()


def test_labels_and_fields_are_in_columns():
    box = on_screen(dialog(**EVERYTHING, dhcp_ipv6_enabled_checkbox=True), 1000, 730)
    fields = [getattr(box, name) for name in (
        "bgp_local_as_input", "bgp_remote_as_input", "ospf_area_id_input", "ospf_dead_interval_input",
        "isis_area_id_input", "isis_hello_interval_input", "dhcp_pool_start_input", "dhcp_pool_end_input",
        "dhcp6_pool_start_input", "dhcp6_pool_end_input", "rocev2_priority_input", "rocev2_dscp_input",
        "vxlan_vni_input", "vxlan_udp_port_input")]
    for column in (fields[::2], fields[1::2]):
        assert len({place(box, field)[0] for field in column}) == 1
        assert len({field.width() for field in column}) == 1
    # The addresses: one line for each family, one column for each value
    for ip in ("ipv4", "ipv6"):
        line = [getattr(box, name.format(ip)) for name in (
            "{}_input", "{}_mask_input", "{}_gateway_input", "loopback_{}_input")]
        assert len({place(box, field)[1] for field in line}) == 1
    for name in ("{}_input", "{}_mask_input", "{}_gateway_input", "loopback_{}_input"):
        assert place(box, getattr(box, name.format("ipv4")))[0] == place(box, getattr(box, name.format("ipv6")))[0]
    box.close()


def test_only_the_fields_of_a_family_that_is_on_can_be_filled_in():
    box = dialog()
    for ip, on in (("ipv4", True), ("ipv6", False)):
        for name in ("{}_input", "{}_mask_input", "{}_gateway_input", "loopback_{}_input"):
            assert getattr(box, name.format(ip)).isEnabled() is on
    fill(box, ipv6_checkbox=True)
    assert box.loopback_ipv6_input.isEnabled() and box.ipv6_gateway_input.isEnabled()


def test_the_form_can_be_used_with_the_keyboard():
    box = on_screen(dialog(ipv6_checkbox=True, bgp_enable_checkbox=True, ospf_enable_checkbox=True,
                           dhcp_enable_checkbox=True, increment_count=3), 1000, 730)
    QApplication.setActiveWindow(box)
    assert box.focusWidget() is box.device_name_input
    places = []
    while box.scroll_content.isAncestorOf(box.focusWidget()) and len(places) < 100:
        field = box.focusWidget()
        x, y = place(box, field)
        places.append((y + field.height() / 2, x))
        box.focusNextPrevChild(True)
    assert 30 < len(places) < 100
    for (y, x), (next_y, next_x) in zip(places, places[1:]):
        assert next_y > y + 6 or (abs(next_y - y) <= 6 and next_x > x), (y, x, next_y, next_x)
    box.close()


def test_the_wheel_changes_no_value():
    """It is for the form, but in a list that was clicked. (That the form
    moves can't be seen here: Qt hands on only a real mouse's.)"""
    box = on_screen(dialog(**EVERYTHING, increment_count=3), 1000, 730)

    def wheel(field):
        at = QPoint(5, 5)
        turn = QWheelEvent(QPointF(at), QPointF(field.mapToGlobal(at)), QPoint(0, -120), QPoint(0, -120),
                           Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
        APP.sendEvent(field, turn)
        return turn.isAccepted()
    lists = [box.bgp_type_combo, box.dhcp_mode_combo, box.template_combo, box.mac_byte_combo]
    for field in lists:
        field.clearFocus()
        assert not wheel(field) and field.currentIndex() == 0, field.toolTip()
        assert not field.focusPolicy() & Qt.WheelFocus & ~Qt.StrongFocus
    box.increment_count.clearFocus()
    assert not wheel(box.increment_count) and box.increment_count.value() == 3
    QApplication.setActiveWindow(box)
    box.increment_count.setFocus()
    assert wheel(box.increment_count) and box.increment_count.value() == 2
    box.close()


def test_a_click_on_a_label_leads_to_its_field():
    box = dialog(**EVERYTHING)
    named = {label.buddy() for label in box.findChildren(QLabel) if label.buddy()}
    fields = [field for name, field in vars(box).items()
              if isinstance(field, QLineEdit) and not re.match("ipv[46]_|loopback_", name)]
    assert len(fields) > 30
    assert [field for field in fields if field not in named] == []


def test_the_texts_are_plain():
    box = dialog(ipv6_checkbox=True, dhcp_ipv6_enabled_checkbox=True, **EVERYTHING)
    widgets = {name: field for name, field in vars(box).items()
               if isinstance(field, (QLineEdit, QComboBox, QCheckBox))}
    for name, field in widgets.items():
        tip = field.toolTip()
        assert not re.search(r"'''|v0\.\d|saga|srv\d", tip), name
        assert len(re.findall(r"[.:](?=\s|$)", tip)) <= 6 and len(tip) < 330, name
    for name in ("dhcp_relay_return_hop_input", "dhcp_pool_router_input", "dhcp_gateway_route_input",
                 "vxlan_bridge_svi_ip_input", "vxlan_local_ip_input", "vxlan_remote_input"):
        assert widgets[name].toolTip(), name
    labels = {label.text() for label in box.findChildren(QLabel)}
    ticks = {tick.text() for tick in box.findChildren(QCheckBox)}
    assert {"IS-IS", "RoCEv2"} <= ticks
    assert {"VLAN", "Prefix", "Hello interval (s)", "Lease time (s)"} <= labels


def test_the_examples_fit_into_their_fields():
    box = on_screen(dialog(mode="edit", **EVERYTHING, ipv4_checkbox=False), 1000, 730)
    for name, field in vars(box).items():
        if isinstance(field, QLineEdit) and shown(box, name) and field.placeholderText():
            assert field.fontMetrics().horizontalAdvance(field.placeholderText()) <= field.width() - 6, name
    box.close()


def test_edit_has_no_template_and_no_number_of_devices():
    box = dialog(mode="edit")
    assert not hasattr(box, "template_combo")
    assert not shown(box, "increment_count") and not shown(box, "batch_group")


@pytest.mark.parametrize("key, wanted", [
    ("ibgp_peer", ("iBGP", "65000", "65000")),
    ("ebgp_peer", ("eBGP", "65000", "65001")),
    ("bgp_ospf_pe", ("eBGP", "65000", "65001")),
])
def test_a_template_chooses_the_type_of_bgp(key, wanted):
    from tests.adddev_dialog import refused, values
    box = dialog()
    # Another one before must not matter.
    for one in ("dhcp_client", "ebgp_peer", key):
        box.template_combo.setCurrentIndex(box.template_combo.findData(one))
    bgp = values(box)["bgp"]
    assert (bgp["mode"], bgp["bgp_asn"], bgp["bgp_remote_asn"]) == wanted
    assert bgp["use_loopback_ip"] and bgp["bgp_neighbor_ipv4"] == "192.168.250.1"
    assert refused(box) == ""
