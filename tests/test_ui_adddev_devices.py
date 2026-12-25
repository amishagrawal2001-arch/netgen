"""Add Device and Edit Device in the real window: the devices that come out."""
from tests.devices_window import run_devices
from tests.test_ui_devdialogs_add_device import run as run_add

BEFORE = """
def shown_and_made(todo):
    \"\"\"The preview of the dialog, and the first, second and last device of it\"\"\"
    w.all_devices.pop(IFACE, None)
    def go(dialog):
        todo(dialog)
        table = dialog.batch_preview
        preview = {table.verticalHeaderItem(r).text(): [table.item(r, c).text() for c in range(table.columnCount())]
                   for r in range(table.rowCount())}
        dialog.ok_button.click()
        return preview
    preview = add(go)[0]
    made = w.all_devices.get(IFACE) or []
    made = [made[0], made[1], made[-1]]
    keys = {"Name": "Device Name", "VLAN": "VLAN", "MAC address": "MAC Address", "IPv4 address": "IPv4",
            "IPv4 gateway": "IPv4 Gateway", "IPv4 loopback": "Loopback IPv4", "IPv6 address": "IPv6",
            "IPv6 gateway": "IPv6 Gateway", "IPv6 loopback": "Loopback IPv6"}
    real = {what: [str(one[key]) for one in made] for what, key in keys.items() if what in preview}
    if "VNI" in preview:
        tunnels = [one["vxlan_config"]["tunnels"][0] for one in made]
        real["VNI"] = [str(t["vni"]) for t in tunnels]
        real["VXLAN endpoints"] = [f"{t['local_ip']} \\u2192 {', '.join(t['remote_peers'])}" for t in tunnels]
    return [preview, real]
"""


def test_the_preview_is_what_is_made():
    out = run_add(BEFORE + """
def plain(d): d.increment_count.setValue(4)
def named(d):
    d.device_name_input.setText("lab"); d.vlan_input.setText("20"); d.increment_count.setValue(3)
    d.ipv6_checkbox.setChecked(True); d.mac_byte_combo.setCurrentIndex(2); d.loopback_ipv6_hextet_combo.setCurrentIndex(0)
def tunnels(d):
    d.vlan_input.setText("30"); d.vxlan_enable_checkbox.setChecked(True); d.increment_count.setValue(5)
    d.increment_checkbox_vxlan.setChecked(True); d.vxlan_vni_increment_combo.setCurrentIndex(1)
w.all_devices["TG 0 - enp160s0f0np0"] = [{"Device Name": name, "device_id": name, "VLAN": "0",
    "Interface": "TG 0 - enp160s0f0np0", "protocols": []} for name in ("device2", "lab_1", "lab_1_2")]
say(plain=shown_and_made(plain), named=shown_and_made(named), tunnels=shown_and_made(tunnels), boxes=BOXES)
""")
    for what in ("plain", "named", "tunnels"):
        preview, real = out[what]
        assert preview == real, what
    assert out["plain"][0]["Name"] == ["device1", "device2_2", "device4"]
    assert out["named"][0]["Name"] == ["lab_1_3", "lab_2", "lab_3"]
    assert out["tunnels"][0]["VNI"] == ["5000", "5010", "5040"]
    assert [box for box in out["boxes"] if box[0] != "information"] == []


def test_edit_shows_the_type_and_the_families_of_the_device():
    out = run_devices('''
    def look(box):
        seen[box.device_name_input.text()] = [
            box.bgp_type_combo.currentData(), box.bgp_remote_as_input.text(),
            box.bgp_toggle_ipv6.isChecked(), box.ospf_toggle_ipv6.isChecked(), box.ospf_toggle_ipv6.isEnabled()]
    seen = {}
    changes = {id: changed(id, look) for id in ("a1", "a2", "a3")}
    say(seen=seen, changes=changes)
    ''', '''
    ALL = dict(ospf_config=OSPF, protocols=["BGP", "OSPF"])
    has(SERVERS[0], row("a1", bgp_config=BGP, **ALL),
        row("a2", bgp_config=dict(BGP, bgp_remote_asn="65010", mode="iBGP"), **ALL),
        row("a3", bgp_config=BGP, ipv6_address="", ipv6_gateway="", **ALL))
    ''')
    assert out["seen"] == {"a1": ["eBGP", "65020", True, True, True],
                           "a2": ["iBGP", "65010", True, True, True],
                           "a3": ["eBGP", "65020", False, False, False]}
    # An edit of something else takes nothing away, also not what the device
    # has no address for.
    assert out["changes"] == {"a1": {}, "a2": {}, "a3": {}}


def test_edit_adds_no_gateway_and_no_bridge_address():
    """The dialog filled in its defaults for a new device when a DHCP server
    without a gateway, or a VXLAN device, was opened for an edit."""
    out = run_devices('''
    rename = lambda box: box.device_name_input.setText("new")
    edit("a1", rename); edit("a2", rename)
    say(gateway=device("a1").get("IPv4 Gateway") or "", dhcp=device("a1")["dhcp_config"].get("gateway") or "",
        tunnel=device("a2")["vxlan_config"]["tunnels"][0])
    ''', '''
    has(SERVERS[0], row("a1", ipv4_gateway="", ipv6_address="", ipv6_gateway="", dhcp_mode="server", protocols=["DHCP"],
        dhcp_config=dict(mode="server", pool_start="10.0.1.100", pool_end="10.0.1.120", lease_time="600",
                         gateway_route=["10.0.1.0/24"], ipv4_enabled=True, ipv6_enabled=False)),
        row("a2", protocols=["VXLAN"], vxlan_config={"tunnels": [dict(
            vni=5001, vlan_id=101, udp_port=4790, enabled=True, local_ip="10.0.2.1", remote_peers=["10.0.8.1"])]}))
    ''')
    assert out["gateway"] == out["dhcp"] == ""
    assert not out["tunnel"].get("bridge_svi_ip")


def test_edit_of_a_dhcp_client_keeps_its_bgp_and_loopback():
    out = run_devices('''
    seen = []
    def look(box):
        seen.extend([box.bgp_enable_checkbox.isChecked(), box.loopback_ipv4_input.text()])
    change = changed("a1", look)
    say(seen=seen, change=change, loopback=device("a1")["Loopback IPv4"], labels=device("a1")["protocols"])
    ''', '''
    has(SERVERS[0], row("a1", bgp_config=BGP, dhcp_config={"mode": "client"}, dhcp_mode="client",
                        protocols=["DHCP", "BGP"], loopback_ipv4="192.0.2.9",
                        ipv4_address="", ipv4_gateway="", ipv6_address="", ipv6_gateway=""))
    ''')
    assert out["seen"] == [True, "192.0.2.9"]
    assert out["change"] == {} and out["loopback"] == "192.0.2.9"
    assert sorted(out["labels"]) == ["BGP", "DHCP"]
