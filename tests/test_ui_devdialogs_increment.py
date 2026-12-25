"""Counting addresses up: what is full carries over, and an end is an end."""
import pytest

from utils.address_increment import increment_ipv4, increment_ipv6, increment_mac


@pytest.mark.parametrize("step, place, want", [
    (1, 0, "192.168.0.3"),
    (1, 1, "192.168.1.2"),
    (254, 0, "192.168.1.0"),
    (256, 1, "192.169.0.2"),
    (600, 1, "192.170.88.2"),       # more than 512: was 192.169.344.2
    (9999, 1, "192.207.15.2"),
])
def test_ipv4(step, place, want):
    assert increment_ipv4("192.168.0.2", step, place) == want


@pytest.mark.parametrize("step, place, want", [
    (1, 5, "2001:db8:1::1"),
    (0x10000, 0, "2001:db8::1:1"),
    (0x20000, 5, "2001:dba::1"),
])
def test_ipv6(step, place, want):
    assert increment_ipv6("2001:db8::1", step, place) == want


@pytest.mark.parametrize("step, place, want", [
    (1, 0, "02:00:00:00:00:ff"),
    (600, 0, "02:00:00:00:03:56"),  # was 02:00:00:00:01:156
    (300, 1, "02:00:00:01:2c:fe"),
])
def test_mac(step, place, want):
    assert increment_mac("02:00:00:00:00:fe", step, place) == want


@pytest.mark.parametrize("increment, start, place", [
    (increment_ipv4, "255.255.255.254", 0),
    (increment_ipv4, "192.168.0.2", 3),
    (increment_ipv6, "ffff::1", 7),
    (increment_mac, "fe:ff:ff:ff:ff:fe", 5),
])
def test_past_the_last_address_is_an_error_for_the_user(increment, start, place):
    with pytest.raises(ValueError, match="addresses end at"):
        increment(start, 100, place)


@pytest.mark.parametrize("increment", [increment_ipv4, increment_ipv6, increment_mac])
@pytest.mark.parametrize("text", ["", "leased", "10.0.0", "02:00"])
def test_what_is_no_address_stays_as_it_is(increment, text):
    assert increment(text, 1, 0) == text


def test_the_devices_tab_counts_in_the_same_way():
    pytest.importorskip("PyQt5")
    from widgets.devices_tab import DevicesTab
    assert DevicesTab._increment_ipv4(None, "192.168.0.2", 600, 1) == "192.170.88.2"
    assert DevicesTab._increment_ipv6(None, "2001:db8::1", 1, 5) == "2001:db8:1::1"
    assert DevicesTab._increment_mac(None, "02:00:00:00:00:fe", 600, 0) == "02:00:00:00:03:56"


def test_several_vxlan_tunnels_get_addresses_that_exist():
    """10.0.255.100 was followed by 10.0.256.100."""
    pytest.importorskip("PyQt5")
    from tests.client_window import run_client
    out = run_client("""
    tab("Devices")
    dt = w.devices_tab
    device = {"Device Name": "device1", "device_id": "id1", "Interface": "TG 0 - ens1f0np0", "IPv4": "10.1.0.1",
              "VLAN": "0", "Status": "Stopped", "protocols": []}
    w.all_devices["TG 0 - ens1f0np0"] = [device]
    dt.update_device_table(w.all_devices); dt.devices_table.selectRow(0)
    said = []
    def go():
        dialog = app.activeModalWidget()
        def add(vni, svi, octet="3rd", count=3):
            dialog.vni_input.setText(vni); dialog.bridge_svi_ip_input.setText(svi)
            dialog.local_endpoint_input.setText("192.0.2.1"); dialog.remote_endpoint_input.setText("192.0.2.2")
            dialog.vlan_id_input.setText("10")
            dialog.increment_checkbox.setChecked(True); dialog.increment_count.setValue(count)
            dialog.svi_ip_octet_combo.setCurrentText(octet)
            before = len(BOXES); dialog.accept()
            said.append([b[2] for b in BOXES[before:]] + [dialog.isVisible()])
        try:
            add("16777214", "10.0.0.1/24"); add("100", "255.255.254.1/24"); add("100", "10.0.254.100/24")
        finally:
            if dialog.isVisible():
                dialog.reject()
    QTimer.singleShot(150, go)
    dt.prompt_add_vxlan()
    say(said=said, tunnels=[[t["vni"], t["bridge_svi_ip"]] for t in device["vxlan_config"]["tunnels"]])
    """)
    vni, svi, fine = out["said"]
    assert "VNI up to 16777216" in vni[0] and vni[1]
    assert "the IPv4 addresses end at 255.255.255.255" in svi[0] and svi[1]
    assert fine == [False]
    assert out["tunnels"] == [[100, "10.0.254.100/24"], [101, "10.0.255.100/24"], [102, "10.1.0.100/24"]]
