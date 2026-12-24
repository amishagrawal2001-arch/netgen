"""Bulk edit of the devices: which rows, which values, which protocols."""
import textwrap

import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402

DEVICES = """
tab("Devices")
dt = w.devices_tab
def add(n, **more):
    d = {"Device Name": f"device{n}", "device_id": f"id{n}", "Interface": "TG 0 - ens1f0np0",
         "MAC Address": f"02:00:00:00:00:0{n}", "IPv4": f"10.0.0.{n}", "IPv6": "", "VLAN": str(n),
         "IPv4 Gateway": "10.0.0.254", "Gateway": "10.0.0.254", "Loopback IPv4": f"192.0.2.{n}",
         "Status": "Stopped", "protocols": [], **more}
    w.all_devices.setdefault("TG 0 - ens1f0np0", []).append(d)
    return d
def in_the_dialog(todo):
    def go():
        dialog = app.activeModalWidget()
        try:
            todo(dialog)
        finally:
            dialog.close()
    QTimer.singleShot(100, go)
    dt._open_bulk_edit_dialog()
def click_apply(dialog):
    next(b for b in dialog.findChildren(QPushButton) if b.text().startswith("Apply")).click()
def fill(dialog, **fields):
    for name, text in fields.items():
        tick, start, step = dialog._fields[name]
        tick.setChecked(True); start.setText(text); step.setValue(1)
"""


def run(code):
    return run_client(DEVICES + textwrap.dedent(code))


def test_the_addresses_count_from_the_right_and_only_on_the_rows_that_show():
    out = run("""
    devices = [add(n, **{"Device Name": name}) for n, name in enumerate(("edge1", "core2", "edge3"), 1)]
    dt.update_device_table(w.all_devices)
    dt._device_filter_input.setText("edge"); pump(.5)
    hidden = [dt.devices_table.isRowHidden(r) for r in range(3)]
    dt.devices_table.selectAll()
    def todo(dialog):
        fill(dialog, ipv4="10.50.0.254", mac="02:11:22:33:44:ff", loopback="192.0.2.100")
        click_apply(dialog)
    in_the_dialog(todo)
    say(hidden=hidden, got=[[d["IPv4"], d["MAC Address"], d["Loopback IPv4"]] for d in devices])
    """)
    assert out["hidden"] == [False, True, False]
    assert out["got"] == [
        ["10.50.0.254", "02:11:22:33:44:ff", "192.0.2.100"],
        ["10.0.0.2", "02:00:00:00:00:02", "192.0.2.2"],
        ["10.50.0.255", "02:11:22:33:45:00", "192.0.2.101"]]


def test_a_value_that_no_device_can_have_is_refused_and_nothing_changes():
    out = run("""
    import copy
    devices = [add(n) for n in (1, 2, 3)]
    before = copy.deepcopy(devices)
    dt.update_device_table(w.all_devices); dt.devices_table.selectAll()
    open_after = []
    for fields in (dict(vlan="4093"), dict(vlan="ten"), dict(ipv4="223.255.255.254"), dict(ipv4="10.0.0.300"),
                   dict(mac="02:00:00:00:00"), dict(mac="01:00:00:00:00:01"), dict(mac="02:ff:ff:ff:ff:fe"),
                   dict(ipv4="0.0.0.0"), dict(ipv4_gw="224.0.0.1"), dict(loopback="127.0.0.1")):
        def todo(dialog):
            fill(dialog, **fields); click_apply(dialog); open_after.append(dialog.isVisible())
        in_the_dialog(todo)
    say(open_after=open_after, texts=[b[2] for b in BOXES], same=before == devices)
    """)
    assert out["open_after"] == [True] * 10 and out["same"]
    for text, part in zip(out["texts"], (
            "device 3 of 3: the last VLAN is 4094", "'ten' is not a VLAN",
            "Device 3 of 3: 224.0.0.0 is no address",
            "'10.0.0.300' is not an IPv4 address", "is not a MAC address",
            "Device 1 of 3: 01:00:00:00:00:01 is a multicast", "Device 3 of 3: 03:00:00:00:00:00 is a multicast",
            "0.0.0.0 is no address", "224.0.0.1 is no address", "127.0.0.1 is no address")):
        assert part in text and "Nothing was changed" in text


def test_switching_off_takes_the_configuration_along():
    """Without it the server kept running the protocol, and the tables kept
    showing it. IS-IS has two names in what is stored."""
    out = run("""
    old = add(1, protocols=["BGP", "ISIS", "OSPF"], Protocols="BGP, ISIS, OSPF",
              bgp_config={"bgp_asn": "65001"}, isis_config={"area_id": "49.0001"},
              is_is_config={"area_id": "49.0001"}, ospf_config={"area_id": "0.0.0.0"})
    other = add(2, protocols=["DHCP", "VXLAN"], dhcp_config={"mode": "client"}, dhcp_mode="client",
                dhcp_lease_ip="10.9.9.9", vxlan_config={"tunnels": [{"vni": 10}]}, VXLAN="VNI 10")
    waiting = add(3, protocols=["BGP"], bgp_config={"_marked_for_removal": True})
    dt.update_device_table(w.all_devices); dt.devices_table.selectAll()
    def todo(dialog):
        for name in ("BGP", "IS-IS", "DHCP", "VXLAN"):
            dialog._proto_checks[name].click()
        say(preview=dialog._preview.toPlainText()); click_apply(dialog)
    in_the_dialog(todo)
    from utils.devices_tab_bgp import is_pending_removal
    say(old=old, other=other, pending=is_pending_removal(waiting, "BGP"))
    """)
    assert "BGP off, IS-IS off, DHCP off, VXLAN off" in out["preview"]
    old, other = out["old"], out["other"]
    assert old["protocols"] == ["OSPF"] and old["Protocols"] == "OSPF"
    assert old["ospf_config"] == {"area_id": "0.0.0.0"}
    assert not old.get("bgp_config") and not old.get("isis_config") and not old.get("is_is_config")
    assert old["_isis_unticked"] and old["_needs_apply"]        # Apply removes it from the server
    assert other["protocols"] == []
    assert not any(other.get(key) for key in (
        "dhcp_config", "dhcp_mode", "dhcp_lease_ip", "vxlan_config", "VXLAN"))
    assert out["pending"]


def test_what_is_switched_off_leaves_the_protocol_tables():
    """They kept their rows, also after an Apply."""
    out = run("""
    for n in (1, 2):
        add(n, protocols=["BGP", "OSPF", "IS-IS", "VXLAN"], VXLAN=f"VNI {n}",
            bgp_config={"bgp_asn": "65001", "ipv4_enabled": True, "bgp_neighbor_ipv4": "10.0.0.254"},
            ospf_config={"area_id": "0.0.0.0", "ipv4_enabled": True},
            isis_config={"area_id": "49.0001", "system_id": f"0000.0000.000{n}", "ipv4_enabled": True},
            vxlan_config={"tunnels": [{"vni": n, "remote_peers": ["192.0.2.9"]}]})
    def shown():
        return [table.rowCount() for table in (dt.bgp_table, dt.ospf_table, dt.isis_table, dt.vxlan_table)]
    dt.update_device_table(w.all_devices); w._update_protocol_tables(); pump(.5)
    before = shown()
    dt.devices_table.selectRow(0)
    def todo(dialog):
        for name in ("BGP", "OSPF", "IS-IS", "VXLAN"):
            dialog._proto_checks[name].click()
        click_apply(dialog)
    in_the_dialog(todo)
    say(before=before, after=shown(), left=rows(dt.bgp_table)[0][0])
    """)
    assert out["before"] == [2, 2, 2, 2]
    assert out["after"] == [1, 1, 1, 1] and out["left"] == "device2"


def test_what_is_not_ticked_stays_as_it_is():
    out = run("""
    d = add(1, protocols=["BGP"], bgp_config={"bgp_asn": "65001"})
    dt.update_device_table(w.all_devices); dt.devices_table.selectAll()
    def todo(dialog):
        say(three_states=[b.isTristate() for b in dialog._proto_checks.values()],
            ticked=[b.isChecked() for b in dialog._proto_checks.values()])
        fill(dialog, vlan="50"); click_apply(dialog)
    in_the_dialog(todo)
    say(device=d)
    """)
    assert out["three_states"] == [False] * 5 and out["ticked"] == [False] * 5
    assert out["device"]["VLAN"] == "50"
    assert out["device"]["protocols"] == ["BGP"] and out["device"]["bgp_config"] == {"bgp_asn": "65001"}
