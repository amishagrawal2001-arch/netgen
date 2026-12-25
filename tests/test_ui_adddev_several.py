"""Add Device: several devices at once. What counts up, and the preview."""
import pytest

from tests.adddev_dialog import dialog, fill, refused, shown, values

from PyQt5.QtTest import QTest  # noqa: E402

TICKS = ("vlan", "mac", "ipv4", "gateway", "ipv6", "loopback", "vxlan")


def ticks(box):
    """The ticks that are shown: {name: is it on}"""
    return {name: getattr(box, f"increment_checkbox_{name}").isChecked()
            for name in TICKS if shown(box, f"increment_checkbox_{name}")}


def preview(box):
    """{what: its values for the first, second and last device}"""
    table = box.batch_preview
    return {table.verticalHeaderItem(row).text(): [
        table.item(row, column).text() for column in range(table.columnCount())]
        for row in range(table.rowCount())}


def problem(box):
    """What is shown in place of the preview after a pause, "" for nothing"""
    QTest.qWait(box._problem_timer.interval() + 60)
    return box.batch_problem_label.text() if shown(box, "batch_problem_label") else ""


def test_the_group_is_there_for_more_than_one_device():
    box = dialog()
    assert not shown(box, "batch_group")
    fill(box, increment_count=2)
    assert shown(box, "batch_group")
    fill(box, increment_count=1)
    assert not shown(box, "batch_group")


def test_only_what_the_device_has_can_count():
    box = dialog(increment_count=3)
    assert ticks(box) == {"vlan": True, "mac": True, "ipv4": True, "gateway": True, "loopback": True}
    fill(box, ipv6_checkbox=True, vxlan_enable_checkbox=True)
    assert ticks(box) == {**dict.fromkeys(TICKS, True), "vxlan": False}
    assert shown(box, "loopback_ipv4_octet_combo") and shown(box, "loopback_ipv6_hextet_combo")
    fill(box, ipv4_checkbox=False)
    assert "ipv4" not in ticks(box)
    assert not shown(box, "loopback_ipv4_octet_combo") and not shown(box, "gateway_octet_combo")


def test_all_shows_whether_all_are_ticked():
    """It stayed ticked when one was unticked, and unticked when all were on."""
    box = dialog(increment_count=3, vlan_input="1")
    assert box.increment_enable_all.isChecked()
    fill(box, increment_checkbox_vlan=False)
    assert not box.increment_enable_all.isChecked()
    fill(box, increment_checkbox_vlan=True)
    assert box.increment_enable_all.isChecked()
    fill(box, vxlan_enable_checkbox=True)
    assert not box.increment_enable_all.isChecked()
    fill(box, increment_enable_all=True)
    assert all(ticks(box).values()) and values(box)["incr_vxlan"]
    fill(box, increment_enable_all=False)
    assert not any(ticks(box).values())


def test_the_positions_keep_their_order():
    """get_values() has the place in the list, counted from the right."""
    box = dialog()
    for combo, first, count in (("ipv4_octet_combo", "4th number", 4), ("gateway_octet_combo", "4th number", 4),
                                ("ipv6_hextet_combo", "8th group", 8), ("mac_byte_combo", "6th byte", 6),
                                ("loopback_ipv4_octet_combo", "IPv4: 4th number", 4),
                                ("loopback_ipv6_hextet_combo", "IPv6: 8th group", 8)):
        field = getattr(box, combo)
        assert (field.itemText(0), field.count()) == (first, count)
    got = values(box)
    assert (got["ipv4_octet"], got["ipv6_hextet"], got["mac_byte"], got["gateway_octet"]) == (1, 5, 0, 1)
    assert (got["loopback_octet"], got["loopback_hextet"]) == (1, 5)
    fill(box, vxlan_vni_increment_combo="VNI +100", vxlan_udp_increment_combo="UDP port +10")
    got = values(box)
    assert (got["vni_step"], got["vxlan_udp_step"]) == (2, 2)


def test_the_preview_follows_each_change():
    box = dialog(increment_count=5, mac_input="02:00:00:00:00:01", vlan_input="10")
    seen = preview(box)
    assert seen["Name"] == ["device1", "device2", "device5"]
    assert seen["VLAN"] == ["10", "11", "14"]
    assert seen["MAC address"] == ["02:00:00:00:00:01", "02:00:00:00:00:02", "02:00:00:00:00:05"]
    assert seen["IPv4 address"] == ["192.168.0.2", "192.168.1.2", "192.168.4.2"]
    assert seen["IPv4 gateway"] == ["192.168.0.1", "192.168.1.1", "192.168.4.1"]
    assert "IPv6 address" not in seen
    fill(box, device_name_input="lab", ipv6_checkbox=True, increment_checkbox_loopback=False,
         ipv4_octet_combo="2nd number", increment_count=2)
    seen = preview(box)
    assert seen["Name"] == ["lab_1", "lab_2"]
    assert seen["IPv4 address"] == ["192.168.0.2", "192.169.0.2"]
    assert seen["IPv6 address"] == ["2001:db8::2", "2001:db8:1::2"]
    assert seen["IPv4 loopback"] == ["192.255.0.1"] * 2


def test_the_preview_has_the_tunnels():
    box = dialog(increment_count=3, vxlan_enable_checkbox=True, increment_checkbox_vxlan=True)
    assert preview(box)["VNI"] == ["5000", "5001", "5002"]
    assert "192.255.0.1" in preview(box)["VXLAN endpoints"][0]


def test_what_is_wrong_is_shown_in_place_of_the_preview():
    box = dialog(increment_count=5, vlan_input="4092")
    said = problem(box)
    assert "last VLAN is 4094" in said and "at most 3 devices" in said
    assert not shown(box, "batch_preview")
    assert refused(box) == said
    fill(box, increment_count=3)
    assert problem(box) == "" and shown(box, "batch_preview")


@pytest.mark.parametrize("half", [
    dict(vlan_input=""), dict(ipv4_input="10.0."),
    dict(ipv4_gateway_input="192."), dict(loopback_ipv4_input="192."), dict(ipv4_mask_input=""), dict(mac_input="02:0"),
    dict(vxlan_enable_checkbox=True, vxlan_vni_input=""), dict(ipv6_checkbox=True, ipv6_input="2001:")])
def test_a_half_typed_value_is_no_problem_yet(half):
    """No message box and no error while the user still types."""
    box = dialog(increment_count=3, increment_checkbox_vxlan=True)
    fill(box, **half)
    assert problem(box) == ""


def test_many_devices_do_not_slow_the_typing_down():
    """Only the devices that are shown are made. The whole check waits."""
    box = dialog(increment_count=10000, increment_checkbox_vlan=False)
    asked = []
    box._batch_problem = lambda: asked.append(1) or ""
    for text in ("1", "10", "100"):
        fill(box, vlan_input=text)
    assert asked == []
    assert box.batch_preview.columnCount() == 3
    QTest.qWait(box._problem_timer.interval() + 60)
    assert asked == [1]
