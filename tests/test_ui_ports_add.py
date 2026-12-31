"""Add Device without a port selected on the left, and on several ports."""
import textwrap

import pytest

pytest.importorskip("PyQt5")
from tests.devices_window import run_devices  # noqa: E402

ADD = r'''
tab("Devices")
A, B, OTHER = "TG 0 - ens1f0np0", "TG 0 - enp160s0f0np0", "TG 1 - ens1f0np0"
def left(*names):
    """Select these on the left: "TG 1", or a port"""
    tree = w.server_tree; tree.clearSelection()
    for server in map(tree.topLevelItem, range(tree.topLevelItemCount())):
        for item in [server, *map(server.child, range(server.childCount()))]:
            if (d._port_key(item) or d._tg_of(server)) in names:
                item.setSelected(True)
    pump(.1)
def dialog(todo, call=None):
    """Open Add Device: what todo(its window) returns"""
    got = []
    def go():
        box = app.activeModalWidget()
        try: got.append(todo(box))
        finally:
            if box.isVisible(): box.reject()
    QTimer.singleShot(60, go); (call or d.prompt_add_device)()
    return got[0] if got else None
def add(ports=None, count=1, **fields):
    """Add devices: ({port: them}, what was said)"""
    before = {one["device_id"] for one in devices()}; BOXES.clear()
    def todo(box):
        if ports: box.iface_input.setText(", ".join(ports))
        box.increment_count.setValue(count)
        for name, value in fields.items():
            field = getattr(box, name)
            field.setText(value) if isinstance(field, QLineEdit) else field.setChecked(value)
        box.ok_button.click()
    dialog(todo)
    new = {port: [one for one in found if one["device_id"] not in before] for port, found in w.all_devices.items()}
    return {port: found for port, found in new.items() if found}, " | ".join(text for _, _, text in BOXES)
def get(new, *keys):
    return {port: [[one.get(key) for key in keys] for one in found] for port, found in new.items()}
def chosen():
    return sorted({d.devices_table.item(i.row(), 0).text() for i in d.devices_table.selectedItems()})
def shown(): return sorted(row[0] for row in rows(d.devices_table))
'''


BEFORE = """
SERVERS[1].url = SERVERS[1].url.replace("127.0.0.1", "localhost")      # another computer
session(*SERVERS)
has(SERVERS[0], row("a1", vlan="9"))
has(SERVERS[1])
"""


def run(code):
    return run_devices(ADD + textwrap.dedent(code), BEFORE)


def test_add_device_opens_without_a_port_on_the_left():
    out = run("""
    left("TG 1"); IN_WINDOW.clear()
    def todo(box):
        field, seen = box.iface_input, []
        seen.append([field.text(), box.focusWidget() is field])
        box.device_name_input.setFocus()
        box.ok_button.click(); seen.append([BOXES[-1][2], box.isVisible(), box.focusWidget() is field])
        w.update_server_tree()          # as every few seconds
        field.open_list(); rows = field._list.list
        seen.append([rows.topLevelItem(i).text(0) for i in range(6)])
        for port in (OTHER,): field._list._take(field._list._rows[port])
        field._list.close(); box.ok_button.click()
        return seen
    say(seen=dialog(todo), said=BOXES[-1][2], asked=IN_WINDOW)
    say(on={port: len(found) for port, found in w.all_devices.items()}, shown=shown(), chosen=chosen())
    """)
    empty, refused, names = out["seen"]
    assert empty == ["", True]
    assert refused == ["Choose the port for the device.", True, True]
    assert names[0].startswith("TG 1 · ") and names[3].startswith("TG 0 · ")
    assert names[1:3] == names[4:6] == ["ens1f0np0", "enp160s0f0np0"]
    assert out["on"] == {"TG 0 - ens1f0np0": 1, "TG 1 - ens1f0np0": 1}
    assert out["said"].startswith("Added 1 device on TG 1 - ens1f0np0.\n\nIt is selected.")
    assert (out["shown"], out["chosen"], out["asked"]) == (["a1", "device1"], ["device1"], [])


def test_what_is_selected_on_the_left_is_in_the_port_field():
    out = run("""
    port = lambda box: box.iface_input.text()
    seen = []
    for names in ([], ["TG 0"], [A], [OTHER, A], ["TG 1", A]):
        left(*names); seen.append(dialog(port))
    home = []
    for names in ([], ["TG 1"], [B]):
        left(*names); home.append(dialog(lambda box: (box.iface_input.setText("bond0"), box.iface_input.problem() or box.chosen_ports())[1]))
    w.server_interfaces.pop(); w.update_server_tree(); left(); home.append(dialog(lambda box: box.iface_input.ports.home))
    w.server_interfaces.clear(); w.update_server_tree(); BOXES.clear()
    say(seen=seen, home=home, none=dialog(port), said=[text for _, _, text in BOXES])
    """)
    a, other = "TG 0 - ens1f0np0", "TG 1 - ens1f0np0"
    assert out["seen"][:3] == ["", "", a]
    assert sorted(out["seen"][3].split(", ")) == [a, other] and out["seen"][4] == a
    assert out["home"] == [
        "Choose the port from the list, or type it as TG 0 - bond0.",
        ["TG 1 - bond0"], ["TG 0 - bond0"], "0"]
    assert out["none"] is None and "server" in out["said"][0].lower()


def test_each_port_gets_as_many_devices_and_all_count_on():
    """The preview, the button and what is made have to be the same."""
    out = run("""
    left("TG 0")
    def todo(box):
        box.iface_input.setText(f"{A}, {B}, {OTHER}"); box.increment_count.setValue(2)
        for name in ("isis", "ospf", "bgp"): getattr(box, name + "_enable_checkbox").setChecked(True)
        box.set_bgp_type("eBGP"); box.bgp_remote_as_input.setText("65001"); box.vlan_input.setText("100")
        table = box.batch_preview
        say(preview={table.verticalHeaderItem(r).text(): [table.item(r, c).text() for c in range(3)] for r in range(table.rowCount())},
            heads=[table.horizontalHeaderItem(c).text() for c in range(3)], button=box.ok_button.text(), label=box._count_label.text())
        box.ok_button.click()
    before = devices(); dialog(todo); made = [one for one in devices() if one not in before]
    new = {port: [one for one in found if one in made] for port, found in w.all_devices.items()}
    say(new=get(new, "Device Name", "VLAN", "IPv4", "Gateway", "Loopback IPv4"), macs=len({one["MAC Address"] for one in made}),
        first=[made[i][key] for key in ("Device Name", "Interface", "VLAN", "MAC Address", "IPv4", "Gateway", "Loopback IPv4") for i in (0, 2, 5)],
        servers=[one["server_url"] == SERVERS[one["tg_id"]].url for one in made], tgs=[one["tg_id"] for one in made],
        cards=[{one[key]["interface"] for key in ("ospf_config", "isis_config")} == {"vlan" + one["VLAN"]} for one in made],
        ids=len({one["isis_config"]["system_id"] for one in made}) + len({one["ospf_config"]["router_id"] for one in made}),
        keys=[one["interface_key"] == one["Interface"] for one in made], said=BOXES[-1][2], chosen=chosen())
    """)
    assert out["new"] == {port: [[f"device{i + 1}", str(100 + i), f"192.168.{i}.2", f"192.168.{i}.1", f"192.255.{i}.1"]
                                 for i in numbers]
                          for port, numbers in (("TG 0 - ens1f0np0", (0, 1)), ("TG 0 - enp160s0f0np0", (2, 3)),
                                                ("TG 1 - ens1f0np0", (4, 5)))}
    assert (out["button"], out["label"]) == ("Add 6 Devices", "Devices per port")
    assert out["heads"] == ["Device 1", "Device 3", "Device 6"]
    assert [value for line in out["preview"].values() for value in line] == out["first"]
    assert out["preview"]["Port"] == ["TG 0 - ens1f0np0", "TG 0 - enp160s0f0np0", "TG 1 - ens1f0np0"]
    assert out["macs"] == 6 and out["ids"] == 12
    assert out["tgs"] == [0, 0, 0, 0, 1, 1]
    assert all(out["servers"] + out["cards"] + out["keys"])
    assert out["said"].startswith("Added 6 devices on 3 ports, 2 on each.\n\nThey are selected.")
    assert out["chosen"] == [f"device{i}" for i in range(1, 7)]


def test_one_device_on_each_of_three_ports_keeps_the_vlan():
    out = run("""
    left(A, B)
    new, said = add([A, B, "TG 0 - ens9f1"], vlan_input="100", dhcp_enable_checkbox=True, ospf_enable_checkbox=True)
    say(new=get(new, "Device Name", "VLAN", "IPv4"), said=said, shown=shown())
    new, _ = add([A, OTHER], vxlan_enable_checkbox=True, increment_checkbox_vxlan=True, ospf_enable_checkbox=True, isis_enable_checkbox=True, dhcp_enable_checkbox=True)
    say(cards=[[one["Interface"], *(one[key]["interface"] for key in ("ospf_config", "isis_config", "dhcp_config")),
                one["vxlan_config"]["tunnels"][0]["underlay_interface"], one["vxlan_config"]["tunnels"][0]["vni"]]
               for found in new.values() for one in found])
    """)
    assert out["new"] == {port: [[f"device{i}", "100", f"192.168.{i - 1}.2"]] for i, port in enumerate(
        ("TG 0 - ens1f0np0", "TG 0 - enp160s0f0np0", "TG 0 - ens9f1"), 1)}
    # The table shows the ports that are selected on the left: that one is not there.
    assert out["shown"] == ["a1", "device1", "device2"]
    assert "Click the server on the left to see all devices." in out["said"]
    assert [one[:4] for one in out["cards"]] == [[port] * 4 for port in ("TG 0 - ens1f0np0", "TG 1 - ens1f0np0")]
    assert [one[4:] for one in out["cards"]] == [["ens1f0np0", 5000], ["ens1f0np0", 5001]]


def test_the_port_in_the_field_counts_not_the_one_on_the_left():
    out = run("""
    left(A)
    new, said = add([OTHER], ospf_enable_checkbox=True, isis_enable_checkbox=True, vlan_input="9")
    one, = new[OTHER]
    say(on=list(new), one=[one["Interface"], one["tg_id"], one["ospf_config"]["interface"], one["isis_config"]["interface"]],
        url=one["server_url"] == SERVERS[1].url, shown=shown(), chosen=chosen(), said=said)
    left(OTHER); say(same=add(["Port: ens1f0np0"], vlan_input="9")[1], other=add([A], vlan_input="9")[1], free=add([B], vlan_input="9")[1])
    """)
    assert out["on"] == ["TG 1 - ens1f0np0"]            # VLAN 9 is used on TG 0 only
    assert out["one"] == ["TG 1 - ens1f0np0", 1, "vlan9", "vlan9"] and out["url"]
    assert out["shown"] == ["a1", "device1"] and out["chosen"] == ["device1"]
    assert "already in use by device 'device1'" in out["same"]
    assert "already in use by device 'a1'" in out["other"]
    assert out["free"].startswith("Added 1 device on TG 0 - enp160s0f0np0.")


def test_a_batch_on_several_ports_is_checked_on_each():
    out = run("""
    left("TG 0")
    say(used=add([B, A], vlan_input="9")[1], none=add([B, OTHER], 2, increment_checkbox_vlan=False)[1],
        high=add([B, OTHER], 2, vlan_input="4092")[1], edge=add([B, OTHER], 2, vlan_input="4091")[1])
    """)
    assert out["used"].startswith("Device 2 of 2: VLAN 9 on TG 0 - ens1f0np0 is already used by 'a1'.")
    assert out["none"].startswith("All 2 devices would use VLAN 0 on the same port.")
    assert out["none"].endswith("or add one device for each port.")
    assert out["high"].startswith("4 devices from VLAN 4092 on need VLANs up to 4095")
    assert out["edge"].startswith("Added 4 devices on 2 ports, 2 on each.")


def test_a_single_port_with_nothing_ticked_makes_all_devices():
    """Before, a batch in which nothing counts made one device."""
    out = run("""
    new, said = add([A, OTHER], **{f"increment_checkbox_{name}": False for name in ("mac", "ipv4", "ipv6", "gateway", "loopback")},
                    loopback_ipv4_input="")
    say(new=get(new, "Device Name", "IPv4"), said=said)
    """)
    assert out["new"] == {"TG 0 - ens1f0np0": [["device1", "192.168.0.2"]], "TG 1 - ens1f0np0": [["device2", "192.168.0.2"]]}
    assert out["said"].startswith("Added 2 devices on 2 ports, 1 on each.")


def test_a_new_device_is_shown_when_the_filter_would_hide_it():
    """Apply takes no hidden row, and it was said to be selected."""
    out = run("""
    import random; random.seed(1)        # the filter finds a MAC address with "a1" in it too
    left(); look = d._device_filter_input
    def hidden(): return [row[0] for n, row in enumerate(rows(d.devices_table)) if d.devices_table.isRowHidden(n)]
    look.setText("device"); add([A], vlan_input="5"); say(fits=[look.text(), hidden(), chosen()])
    look.setText("a1"); before = hidden()
    said = add([B], vlan_input="5")[1]; say(new=[before, look.text(), hidden(), chosen()], said=said)
    d.apply_button.click(); wait(lambda: posts(SERVERS[0], "device/apply"))
    say(sent=[body["device_name"] for _, body in posts(SERVERS[0], "device/apply")])
    select("a1"); d.copy_selected_device(); left(B); look.setText("device"); BOXES.clear()
    d.paste_device_to_interface(); say(pasted=[look.text(), hidden(), chosen()], told=BOXES[-1][2])
    """)
    assert out["fits"] == ["device", ["a1"], ["device1"]]       # the filter stays when it can
    assert out["new"] == [["device1"], "", [], ["device2"]]
    assert "It is selected." in out["said"] and out["sent"] == ["device2"]
    assert out["pasted"] == ["", [], ["a1_Copy"]] and "It is selected." in out["told"]


def test_apply_sends_each_device_to_its_own_server():
    """Also when nothing is selected on the left, as after the start."""
    out = run("""
    left(); w.server_url = None
    add([A, OTHER], vlan_input="5"); BOXES.clear(); [s.asked.clear() for s in SERVERS]
    d.apply_selected_device_with_arp()
    wait(lambda: all(posts(s, "device/apply") for s in SERVERS))
    say(sent=[[(body["device_name"], body["interface"]) for _, body in posts(s, "device/apply")] for s in SERVERS], said=BOXES)
    """)
    assert out["sent"] == [[["device1", "ens1f0np0"]], [["device2", "ens1f0np0"]]]
    assert not any("select a server" in text for _, _, text in out["said"])


def test_the_hint_for_the_other_end_has_a_part_for_each_port():
    out = run("""
    from utils.upstream_hints import render_all
    def hint(ports, count):
        def todo(box):
            box.iface_input.setText(", ".join(ports)); box.increment_count.setValue(count); box.vlan_input.setText("100")
            data = box._snapshot_for_upstream_hint()
            return data if count * len(ports) == 1 else render_all(data)["cisco"]
        return dialog(todo)
    say(one=hint([A], 1)["interface"], single=hint([A], 2), two=hint([A, OTHER], 2), each=hint([A, OTHER], 1))
    """)
    assert out["one"] == "TG 0 - ens1f0np0" and "At the other end" not in out["single"]
    _, first, second = out["two"].split("! ##### At the other end of ")
    assert first.startswith("TG 0 - ens1f0np0 ") and second.startswith("TG 1 - ens1f0np0 ")
    assert [vlan for vlan in range(100, 104) if f"dot1Q {vlan}" in first] == [100, 101]
    assert [vlan for vlan in range(100, 104) if f"dot1Q {vlan}" in second] == [102, 103]
    assert out["each"].count("encapsulation dot1Q 100\n") == 2
