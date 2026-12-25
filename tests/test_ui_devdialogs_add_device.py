"""Add Device: a batch that the server would take, values that exist, and a
window that fits the screen."""
import textwrap

import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402

ADD = """
tab("Devices")
dt = w.devices_tab
IFACE = "TG 0 - ens1f0np0"
def devices():
    return [d for card in w.all_devices.values() for d in card]
def add(todo):
    \"\"\"Add Device on the first port. What todo(dialog) returns comes back;
    the dialog that is still open after it is closed.\"\"\"
    top = w.server_tree.topLevelItem(0); w.server_tree.clearSelection()
    w.server_tree.setCurrentItem(top.child(0)); top.child(0).setSelected(True)
    got = []
    def go():
        dialog = app.activeModalWidget()
        try:
            got.append(todo(dialog)); got.append(dialog.isVisible())
        finally:
            if dialog.isVisible():
                dialog.reject()
    QTimer.singleShot(150, go)
    dt.prompt_add_device()
    return got
def try_it(**fields):
    \"\"\"Fill in and click Add Device. -> what the warning said, "" for none\"\"\"
    before = len(BOXES)
    def todo(dialog):
        for name, value in fields.items():
            field = getattr(dialog, name)
            for call in ("setChecked" if isinstance(field, QCheckBox) else None,
                         "setCurrentText" if isinstance(field, QComboBox) else None,
                         "setValue" if isinstance(field, QSpinBox) else None, "setText"):
                if call:
                    getattr(field, call)(value); break
        dialog.ok_button.click()
    add(todo)
    return " ".join(text for kind, _, text in BOXES[before:] if kind != "information")
"""


def run(code):
    return run_client(ADD + textwrap.dedent(code))


def test_a_batch_gets_a_vlan_and_a_gateway_for_each_device():
    out = run("""
    def ticks(dialog):
        return [dialog.increment_checkbox_vlan.isChecked(), dialog.increment_checkbox_gateway.isChecked()]
    def todo(dialog):
        seen = [ticks(dialog)]
        dialog.increment_count.setValue(3); seen.append(ticks(dialog))
        dialog.increment_checkbox_gateway.setChecked(False)
        dialog.increment_count.setValue(4); seen.append(ticks(dialog))      # as the user wants it
        dialog.increment_checkbox_gateway.setChecked(True)
        dialog.vlan_input.setText("100"); dialog.mtu_input.setText("9000")
        dialog.ok_button.click()
        return seen
    say(seen=add(todo)[0], warnings=[b for b in BOXES if b[0] != "information"])
    say(made=[[d[k] for k in ("VLAN", "IPv4", "IPv4 Gateway", "Loopback IPv4", "MTU")] for d in devices()])
    """)
    assert out["seen"] == [[False, False], [True, True], [True, False]]
    assert out["warnings"] == []
    assert out["made"] == [[str(100 + i), f"192.168.{i}.2", f"192.168.{i}.1", f"192.255.{i}.1", "9000"]
                           for i in range(4)]


def test_a_batch_that_the_server_would_refuse_is_not_added():
    """The check looked at the first device only."""
    out = run("""
    say(same_vlan=try_it(increment_count=3, increment_checkbox_vlan=False),
        last_vlan=try_it(increment_count=10, vlan_input="4090"),
        gateway=try_it(increment_count=3, increment_checkbox_gateway=False),
        position=try_it(increment_count=3, ipv4_octet_combo="4th number", increment_checkbox_gateway=True),
        broadcast=try_it(increment_count=300, ipv4_octet_combo="4th number", gateway_octet_combo="4th number",
                         ipv4_gateway_input=""),
        end=try_it(increment_count=300, ipv4_octet_combo="1st number", gateway_octet_combo="1st number"),
        loopback=try_it(increment_count=3, increment_checkbox_loopback=False),
        mac=try_it(increment_count=3, mac_byte_combo="1st byte"),
        same_vni=try_it(increment_count=3, vxlan_enable_checkbox=True, vxlan_vni_input="5000"),
        vni=try_it(increment_count=3, vxlan_enable_checkbox=True, increment_checkbox_vxlan=True,
                   vxlan_remote_input="192.0.2.1", vxlan_vni_input="16777214"))
    w.all_devices[IFACE] = [{"Device Name": "other", "device_id": "x", "Interface": IFACE, "VLAN": "12",
                             "Loopback IPv4": "192.255.4.1", "protocols": []}]
    say(vlan_in_use=try_it(increment_count=5, vlan_input="10"),
        loopback_in_use=try_it(increment_count=5, vlan_input="20", loopback_ipv4_input="192.255.0.1"),
        made=len(devices()))
    """)
    for what, *parts in (
            ("same_vlan", "3 devices", "only one device for each port and VLAN", "Tick VLAN"),
            ("last_vlan", "up to 4099", "the last VLAN is 4094", "at most 5"),
            ("gateway", "Device 2 of 3", "192.168.0.1 is not in the subnet of 192.168.1.2/24", "tick Gateway"),
            ("position", "Device 2 of 3", "192.168.1.1 is not in the subnet of 192.168.0.3/24", "Untick Gateway"),
            ("broadcast", "Device 254 of 300", "192.168.0.255 is the broadcast address"),
            ("end", "Device 33 of 300", "224.168.0.2 is no address for a device"),
            ("loopback", "Device 2 of 3", "192.255.0.1 is already used by device 1", "Tick Loopback"),
            ("mac", "Device 2 of 3", "03:", "multicast"),
            ("same_vni", "3 devices", "VNI 5000", "only one device for each VNI", "Tick VXLAN"),
            ("vni", "VNI up to 16777216", "16777215"),
            ("vlan_in_use", "Device 3 of 5", "VLAN 12 on TG 0 - ens1f0np0 is already used by 'other'"),
            ("loopback_in_use", "Device 5 of 5", "192.255.4.1 is already used by 'other'")):
        for part in parts:
            assert part in out[what], (what, out[what])
    assert out["made"] == 1


def test_each_template_makes_a_batch_too():
    """A DHCP server is its own gateway, which was refused for a batch only."""
    out = run("""
    from utils.device_templates import list_templates
    def three(key, **fields):
        w.all_devices.clear()
        def choose(dialog):
            dialog.template_combo.setCurrentIndex(dialog.template_combo.findData(key))
            dialog.increment_count.setValue(3)
            for name, on in fields.items():
                getattr(dialog, name).setChecked(on)
            dialog.ok_button.click()
        before = len(BOXES); add(choose)
        said = " ".join(b[2] for b in BOXES[before:] if b[0] != "information")
        return [said, [[d["VLAN"], d["IPv4"] or d["IPv6"], d["IPv4 Gateway"] or d["IPv6 Gateway"]] for d in devices()],
                [t["vni"] for d in devices() for t in d["vxlan_config"].get("tunnels", [])]]
    say(all={t["key"]: three(t["key"]) for t in list_templates()},
        vxlan=three("vxlan_vtep", increment_checkbox_vxlan=True),
        one_address=three("dhcp_server", increment_checkbox_ipv4=False, increment_checkbox_gateway=False))
    """)
    assert len(out["all"]) > 10
    said, made, _ = out["all"].pop("vxlan_vtep")
    assert "VNI 10000" in said and "Tick VXLAN" in said and not made
    assert {key: (said, len(made)) for key, (said, made, _) in out["all"].items()} == dict.fromkeys(out["all"], ("", 3))
    assert out["all"]["dhcp_server"][1] == [[str(10 + i), f"172.16.{30 + i}.1", f"172.16.{30 + i}.1"] for i in range(3)]
    assert out["vxlan"][0] == "" and out["vxlan"][2] == [10000, 10001, 10002]
    assert out["one_address"][:2] == ["", [[str(10 + i), "172.16.30.1", "172.16.30.1"] for i in range(3)]]


def test_the_gateway_counts_only_when_the_devices_cannot_share_it():
    out = run("""
    def three(*fields):
        w.all_devices.clear()
        said = try_it(**{"increment_count": 3, **dict(fields)})
        return [said, [d["IPv4 Gateway"] for d in devices()]]
    fourth, gateway_4th = ("ipv4_octet_combo", "4th number"), ("gateway_octet_combo", "4th number")
    ticked = ("increment_checkbox_gateway", True)
    say(third=three(), last_octet=three(fourth),
        wide=three(("ipv4_input", "10.0.0.2"), ("ipv4_mask_input", "16"), ("ipv4_gateway_input", "10.0.0.1")),
        wide_first=three(("ipv4_mask_input", "16"), ("increment_count", 3)),
        full=three(fourth, ("increment_count", 300)),
        by_hand=three(("ipv4_mask_input", "16"), ticked),
        of_another=three(fourth, gateway_4th, ticked),
        ipv6=three(("ipv4_checkbox", False), ("ipv6_checkbox", True), ("ipv6_hextet_combo", "8th group"), ticked),
        position=three(gateway_4th),
        from_the_start=three(("ipv4_input", "192.168.0.255")))
    """)
    assert out["third"] == ["", ["192.168.0.1", "192.168.1.1", "192.168.2.1"]]
    assert out["last_octet"] == ["", ["192.168.0.1"] * 3]
    assert out["wide"] == ["", ["10.0.0.1"] * 3]
    assert out["wide_first"] == ["", ["192.168.0.1"] * 3]
    assert out["by_hand"] == ["", ["192.168.0.1", "192.168.1.1", "192.168.2.1"]]
    # What the message says to do has to work.
    for what, problem, way_out in (
            ("full", "Device 2 of 300: gateway 192.168.1.1", "count IPv4 at another position, or choose fewer"),
            ("of_another", "Device 2 of 3: its gateway 192.168.0.2 is the address of device 1", "Untick Gateway"),
            ("ipv6", "Device 2 of 3: its gateway 2001:db8::2 is the address of device 1", "Untick Gateway"),
            ("position", "gateway 192.168.0.2 is not in the subnet of 192.168.1.2/24",
             "count Gateway at the same position as IPv4"),
            ("from_the_start", "Device 1 of 3: 192.168.0.255 is the broadcast address", "Choose another IPv4 address")):
        said, made = out[what]
        assert problem in said and way_out in said and not made, (what, said)


def test_a_large_batch_has_only_addresses_that_exist():
    out = run("""
    start = time.monotonic()
    said = try_it(increment_count=600, vlan_input="1", ipv6_checkbox=True)
    say(said=said, seconds=time.monotonic() - start,
        last=[devices()[-1][k] for k in ("IPv4", "IPv4 Gateway", "IPv6", "Loopback IPv4", "VLAN")],
        different=len({d["MAC Address"] for d in devices()}))
    import ipaddress
    for d in devices():
        ipaddress.ip_address(d["IPv4"]); ipaddress.ip_address(d["IPv6"]); ipaddress.ip_address(d["IPv4 Gateway"])
        assert all(len(byte) == 2 for byte in d["MAC Address"].split(":")), d
    """)
    assert out["said"] == ""
    assert out["last"] == ["192.170.87.2", "192.170.87.1", "2001:db8:257::2", "193.1.87.1", "600"]
    assert out["different"] == 600


def test_numbers_that_cannot_be_are_refused():
    """The fields keep what is half typed, so "99999" or "00:11" went out."""
    out = run("""
    say(vlan=try_it(vlan_input="5000"), no_vlan=try_it(vlan_input=""), mtu=try_it(mtu_input="20"),
        mac=try_it(mac_input="02:00:00"), multicast=try_it(mac_input="01:00:00:00:00:01"),
        local=try_it(bgp_enable_checkbox=True, bgp_local_as_input="0"),
        remote=try_it(bgp_enable_checkbox=True, bgp_remote_as_input="4294967296"), made=len(devices()))
    say(largest=try_it(bgp_enable_checkbox=True, bgp_type_combo="eBGP (another AS)",
                       bgp_local_as_input="4200000000", bgp_remote_as_input="4294967295", mtu_input=""))
    say(device=devices()[0])
    """)
    assert out["vlan"] == out["no_vlan"] == "VLAN must be a number from 0 to 4094."
    assert out["mtu"] == "MTU must be a number from 68 to 9216."
    assert "02:00:00" in out["mac"] and "six bytes" in out["mac"]
    assert "multicast" in out["multicast"]
    assert out["local"] == "BGP Local AS must be a number from 1 to 4294967295."
    assert out["remote"] == "BGP Remote AS must be a number from 1 to 4294967295."
    assert out["made"] == 0
    assert out["largest"] == ""
    assert out["device"]["bgp_config"]["bgp_asn"] == "4200000000"
    assert out["device"]["bgp_config"]["bgp_remote_asn"] == "4294967295"
    assert out["device"]["MTU"] == "1500"


def test_the_dialog_fits_the_screen_and_nothing_is_out_of_reach():
    """On a small screen the buttons and the Gateway position could not be
    reached: the dialog was wider, and had no bar for that."""
    out = run("""
    def todo(dialog):
        area = dialog.scroll_area
        small = [dialog.width(), dialog.height()]
        reach = area.horizontalScrollBar().maximum() + area.viewport().width()
        wide = dialog.scroll_content.minimumSizeHint().width()
        dialog.resize(1020, 640); pump(.2)
        return dict(small=small, reach=reach, wide=wide, hidden=area.horizontalScrollBar().maximum())
    screen = app.primaryScreen().availableGeometry()
    say(screen=[screen.width(), screen.height()], **add(todo)[0])
    """)
    assert out["small"][0] <= out["screen"][0] and out["small"][1] <= out["screen"][1]
    assert out["reach"] >= out["wide"]
    assert out["hidden"] == 0       # 1280x720: all of it, without scrolling to the side


FORCE = """
def answer(request):
    asked.append([request.body["device_id"], request.body.get("force")])
    if request.body.get("force"):
        return 200, {"success": True}
    return 409, {"error": "in use by 'device1'", "code": "duplicate_iface_vlan", "force_supported": True,
                 "conflicting_device_id": conflict, "conflicting_device_name": "device1"}
asked, conflict = [], "id1"
SERVERS[0].answers["/api/device/apply"] = answer
card = w.all_devices.setdefault(IFACE, [])
for n in (1, 2):
    card.append({"Device Name": f"device{n}", "device_id": f"id{n}", "Interface": IFACE, "VLAN": "7",
                 "MAC Address": f"02:00:00:00:00:0{n}", "IPv4": f"10.0.0.{n}", "IPv6": "", "Status": "Stopped",
                 "protocols": [], "_needs_apply": True})
def close_the_results():
    if app.activeModalWidget():
        app.activeModalWidget().done(0)
closer = QTimer(); closer.timeout.connect(close_the_results); closer.start(100)
def apply():
    dt.update_device_table(w.all_devices); dt.devices_table.clearSelection()
    dt.devices_table.selectRow(1); del asked[:], BOXES[:]
    dt.apply_selected_device_with_arp(); wait(lambda: asked, 5); pump(1.5)
    return [title for kind, title, _ in BOXES if kind == "question"]
"""


def test_force_apply_is_not_offered_against_a_device_of_this_client():
    """Yes would delete the other device of the same batch."""
    out = run(FORCE + textwrap.dedent("""
    ours = apply()
    conflict = "gone"
    say(ours=ours, stale=apply(), forced=asked)
    """))
    assert out["ours"] == []
    assert len(out["stale"]) == 1 and "orce" in out["stale"][0]
    assert ["id2", True] in out["forced"]
