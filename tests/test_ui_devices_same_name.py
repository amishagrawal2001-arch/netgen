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
