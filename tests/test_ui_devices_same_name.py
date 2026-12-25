"""Two servers have a device of the same name: every action goes to the device
of the selected row, and to its own server."""
import pytest

pytest.importorskip("PyQt5")
from tests.devices_window import run_devices  # noqa: E402

# a1 is on the first server, b2 on the second, both are called "router"
TWINS = '''
FULL = dict(name="router", bgp_config=BGP, ospf_config=OSPF, isis_config=ISIS,
            protocols=["BGP", "OSPF", "IS-IS"])
has(SERVERS[0], row("a1", **FULL)); has(SERVERS[1], row("b2", **FULL))
'''


def test_device_table():
    out = run_devices('''
    say(names=[r[0] for r in rows(d.devices_table)])
    edit("b2", lambda box: box.ipv4_input.setText("10.0.2.7"))
    cell("b2", d.COL["VLAN"]).setText("7"); pump(.1)
    say(edited=[device("b2")["IPv4"], device("b2")["VLAN"]],
        other=[device("a1")["IPv4"], device("a1")["VLAN"], bool(device("a1").get("_needs_apply"))])

    select("b2"); d.copy_selected_device()
    copied = w.copied_device
    say(copied=[c["device_id"] for c in (copied if isinstance(copied, list) else [copied])])

    def sent(act, path):
        """(server, device id) of the requests that `act` makes."""
        for s in SERVERS: s.asked.clear()
        select("b2"); act()
        wait(lambda: any(posts(s, path) for s in SERVERS)); pump(.4)
        return [(n, body["device_id"]) for n, s in enumerate(SERVERS) for _, body in posts(s, path)]
    say(start=sent(d.start_selected_devices, "/start"), stop=sent(d.stop_selected_devices, "/stop"),
        silent=sent(d.apply_selected_device_silent, "/apply"),
        apply=sent(d.apply_selected_device_with_arp_chain, "/apply"))
    pump(.5)
    say(remove=sent(d.remove_selected_device, "/remove"))
    wait(lambda: not device("b2"))
    say(left=[one["device_id"] for one in devices()], rows=[r[0] for r in rows(d.devices_table)])
    ''', TWINS)
    assert out["names"] == ["router", "router"]
    assert out["edited"] == ["10.0.2.7", "7"]
    assert out["other"] == ["10.0.1.1", "0", False]
    assert out["copied"] == ["b2"]
    for action in ("start", "stop", "silent", "apply", "remove"):
        assert set(map(tuple, out[action])) == {(1, "b2")}, action
    assert out["left"] == ["a1"] and out["rows"] == ["router"]


def test_protocol_tables():
    """The first cell has the name, so the row of the other device was found."""
    out = run_devices('''
    from widgets.add_bgp_dialog import AddBgpDialog
    tables = {"bgp": (d.bgp_table, 6, "65099"), "ospf": (d.ospf_table, 2, "0.0.0.9"),
              "isis": (d.isis_table, d.isis_table.columnCount() and 10, "7")}
    key = {"bgp": "bgp_remote_asn", "ospf": "area_id_ipv4", "isis": "hello_multiplier"}
    for name, (table, column, text) in tables.items():
        cell("b2", column, table).setText(text); pump(.2)
    say(edited=[device("b2")[n + "_config"].get(key[n]) for n in tables],
        other=[device("a1")[n + "_config"].get(key[n]) for n in tables],
        marks=[device(i).get("_needs_apply") for i in ("a1", "b2")])

    asked = {}
    for name, act in (("bgp", d.apply_bgp_configurations), ("ospf", d.apply_ospf_configurations),
                      ("isis", d.apply_isis_configurations)):
        for s in SERVERS: s.asked.clear()
        select("b2", tables[name][0]); act()
        wait(lambda: any(posts(s, name + "/configure") for s in SERVERS)); pump(.6)
        asked[name] = [(n, b["device_id"]) for n, s in enumerate(SERVERS) for _, b in posts(s, name + "/configure")]
    say(asked=asked)

    gone = {}
    for name, act in (("bgp", d.prompt_delete_bgp), ("ospf", d.ospf_handler.prompt_delete_ospf),
                      ("isis", d.prompt_delete_isis)):
        select("b2", tables[name][0]); act(); pump(.2)
        gone[name] = [json.dumps(device(i)[name + "_config"], sort_keys=True) for i in ("a1", "b2")]
    say(untouched=[gone[n][0] == json.dumps(dict(c), sort_keys=True) for n, c in
                   (("bgp", BGP), ("ospf", OSPF), ("isis", ISIS))],
        changed=[device("b2")["bgp_config"]["bgp_neighbor_ipv4"], device("b2")["ospf_config"]["ipv4_enabled"],
                 device("b2")["isis_config"]["ipv4_enabled"]])
    ''', TWINS)
    assert out["edited"] == ["65099", "0.0.0.9", "7"]
    assert out["other"] == ["65020", "0.0.0.1", "4"]
    assert out["marks"][0] is None and "BGP/ipv4" in out["marks"][1]
    assert out["asked"] == {name: [[1, "b2"]] for name in ("bgp", "ospf", "isis")}
    assert out["untouched"] == [True, True, True]
    assert out["changed"] == ["10.0.1.9", False, False]


def test_add_and_edit_a_protocol():
    out = run_devices('''
    import widgets.add_bgp_dialog, widgets.add_ospf_dialog, widgets.add_isis_dialog
    dialogs = (widgets.add_bgp_dialog.AddBgpDialog, widgets.add_ospf_dialog.AddOspfDialog,
               widgets.add_isis_dialog.AddIsisDialog)
    for one in dialogs:
        one.exec_ = lambda box: box.Accepted
    for add in (d.prompt_add_bgp, d.ospf_handler.prompt_add_ospf, d.isis_handler.prompt_add_isis):
        select("b2"); add(); pump(.1)
    say(added=[bool(device(i).get(k)) for i in ("a1", "b2") for k in ("bgp_config", "ospf_config", "isis_config")])

    def change(box):
        box.bgp_remote_asn_input.setText("65077"); box.bgp_neighbor_ipv4_input.setText("10.0.2.99")
        return box.Accepted
    dialogs[0].exec_ = change
    select("b2", d.bgp_table); d.prompt_edit_bgp(); pump(.1)
    say(edited=[device("b2")["bgp_config"][k] for k in ("bgp_remote_asn", "bgp_neighbor_ipv4")], other=device("a1").get("bgp_config"),
        selected=sorted({i.row() for i in d.bgp_table.selectedIndexes()}), at=line("b2", d.bgp_table))
    ''', '''
    has(SERVERS[0], row("a1", "router")); has(SERVERS[1], row("b2", "router"))
    ''')
    assert out["added"] == [False] * 3 + [True] * 3
    assert out["edited"] == ["65077", "10.0.2.99"] and out["other"] is None
    assert out["selected"] == [out["at"]]       # Apply goes to the edited row


def test_status_config_and_history_come_from_its_own_server():
    out = run_devices('''
    seen = []
    _tab._DeviceConfigViewerDialog.exec_ = lambda box: seen.append("shown")
    _tab._DeviceStateHistoryDialog.exec_ = lambda box: seen.append("shown")
    def asked(act, path):
        for s in SERVERS: s.asked.clear()
        select("b2"); d.devices_table.setCurrentCell(line("b2"), 0); act()
        wait(lambda: any(p.startswith(path) for s in SERVERS for _, p, _ in s.asked), 3); pump(.3)
        return [[n, p] for n, s in enumerate(SERVERS) for _, p, _ in s.asked if "/b2" in p or "/a1" in p]
    say(config=asked(d._show_selected_device_config, DEVICES + "/b2"),
        history=asked(d._show_selected_device_history, DEVICES + "/b2/history"), seen=seen)
    SERVERS[1].answers[DEVICES + "/b2"] = dict(row("b2", "router"), status="Stopped")
    polled = asked(d.poll_device_status, DEVICES + "/b2")
    wait(lambda: device("b2")["Status"] == "Stopped", 4)
    say(polled=sorted(polled), status=[device("a1")["Status"], device("b2")["Status"]])
    ''', TWINS)
    where = "/api/device/database/devices"
    assert out["config"] == [[1, f"{where}/b2"]] and "shown" in out["seen"]
    assert out["history"] and all(n == 1 and p.startswith(f"{where}/b2/history") for n, p in out["history"])
    assert [0, f"{where}/a1"] in out["polled"] and [1, f"{where}/b2"] in out["polled"]
    assert [0, f"{where}/b2"] not in out["polled"] and [1, f"{where}/a1"] not in out["polled"]
    assert out["status"] == ["Running", "Stopped"]


def test_vxlan_tunnels():
    """Apply and Delete of a tunnel, while the client is on the first server."""
    out = run_devices('''
    remove = "/api/device/vxlan/remove"
    for s in SERVERS: s.answers[("POST", remove)] = {"success": True}
    w.server_url = SERVERS[0].url; w.server_tree.clearSelection()
    d.vxlan_handler.refresh_vxlan_table(); wait(lambda: d.vxlan_table.rowCount() == 2); pump(.3)
    select("b2", d.vxlan_table); d.apply_vxlan_configurations()
    told(); pump(.3)
    say(applied=[[b["device_id"] for _, b in posts(s, "/apply")] for s in SERVERS])
    select("b2", d.vxlan_table); d.vxlan_handler.delete_selected_vxlan_tunnels(); pump(.5)
    say(deleted=[[b.get("device_id") for _, b in posts(s, remove)] for s in SERVERS],
        left=[bool(device(i).get("vxlan_config")) for i in ("a1", "b2")])
    ''', '''
    VX = dict(vni=5000, vlan_id=100, udp_port=4789, enabled=True, local_ip="10.0.1.1", remote_peers=["10.0.8.1"])
    has(SERVERS[0], row("a1", "router", vxlan_config=VX, protocols=["VXLAN"]))
    has(SERVERS[1], row("b2", "router", vxlan_config=VX, protocols=["VXLAN"]))
    ''')
    assert out["applied"] == [[], ["b2"]]
    assert out["deleted"] == [[], ["b2"]] and out["left"] == [True, False]


def test_a_pasted_device_belongs_to_the_server_it_is_pasted_to():
    out = run_devices('''
    device("b2").update(server_url=SERVERS[1].url, server_id="1", tg_id="1", interface_key="TG 1 - ens1f0np0")
    select("b2"); d.copy_selected_device()
    port = w.server_tree.topLevelItem(0).child(0)
    w.server_tree.clearSelection(); w.server_tree.setCurrentItem(port); pump(.2)
    d.paste_device_to_interface(); pump(.2)
    new = next(one for one in devices() if one["device_id"] not in ("a1", "b2"))
    say(place=new["Interface"], own=d._server_of(new) == SERVERS[0].url,
        kept=[k for k in ("server_url", "server_id", "tg_id", "interface_key") if k in new])
    ''', TWINS)
    assert out["place"].startswith("TG 0 - ") and out["own"] and out["kept"] == []


def test_the_status_is_shown_in_the_row_of_its_own_device():
    out = run_devices('''
    d.update_device_table(w.all_devices); pump(1)
    say(shown=[cell(i, d.COL["Status"]).toolTip() for i in ("a1", "b2")])
    ''', '''
    has(SERVERS[0], row("a1", "edge", status="Stopped"))
    has(SERVERS[1], row("b2", "edge", arp_status="Resolved", arp_ipv4_resolved=1,
                        arp_ipv6_resolved=1, arp_gateway_resolved=1))
    ''')
    assert out["shown"] == ["Device Stopped", "ARP resolved"]


def test_the_session_keeps_both_with_their_changes():
    out = run_devices('''
    for one, asn in (("a1", "65091"), ("b2", "65092")):
        d.bgp_table.item(line(one, d.bgp_table), 6).setText(asn); pump(.1)
    say(saved=w._save_session_impl()[0])
    w.all_devices.clear()
    w.load_session(); pump(.5)
    say(after=[[one["device_id"], one["Device Name"], one["Interface"], one["bgp_config"]["bgp_remote_asn"], one["_needs_apply"]]
               for one in devices()], rows=d.devices_table.rowCount())
    ''', '''
    has(SERVERS[0], row("a1", "edge", bgp_config=BGP, protocols=["BGP"]))
    has(SERVERS[1], row("b2", "edge", bgp_config=BGP, protocols=["BGP"]))
    ''')
    assert out["saved"] is True
    assert sorted(out["after"]) == [["a1", "edge", "TG 0 - ens1f0np0", "65091", "BGP/ipv4"],
                                    ["b2", "edge", "TG 1 - ens1f0np0", "65092", "BGP/ipv4"]]
    assert out["rows"] == 2
