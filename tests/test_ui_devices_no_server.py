"""A device stays in the list when its server is taken out of the client. The
server that is selected then is another one: nothing goes there."""
import pytest

pytest.importorskip("PyQt5")
from tests.devices_window import run_devices  # noqa: E402

FULL = '''
VX = dict(vni=5000, vlan_id=100, udp_port=4789, enabled=True, local_ip="10.0.1.1", remote_peers=["10.0.8.1"])
FULL = dict(bgp_config=BGP, ospf_config=OSPF, isis_config=ISIS, vxlan_config=VX,
            protocols=["BGP", "OSPF", "IS-IS", "VXLAN"])
has(SERVERS[0], row("a1", **FULL)); has(SERVERS[1], row("b2", **FULL))
'''


def test_nothing_is_sent_to_another_server():
    out = run_devices('''
    _tab.MultiDeviceResultsDialog.open = _results
    QMessageBox.exec_ = lambda box: BOXES.append(("results", box.windowTitle(), box.text())) or QMessageBox.Ok
    w.server_interfaces[:] = [s for s in w.server_interfaces if s["address"] != SERVERS[1].url]
    said = {}
    for name, act, table in (("start", d.start_selected_devices, None), ("stop", d.stop_selected_devices, None),
                             ("bgp", d.apply_bgp_configurations, d.bgp_table), ("ospf", d.apply_ospf_configurations, d.ospf_table),
                             ("isis", d.apply_isis_configurations, d.isis_table), ("vxlan", d.apply_vxlan_configurations, None),
                             ("device", d.apply_selected_device_with_arp, None)):
        BOXES.clear(); select("b2", table); act(); told(); pump(.3)
        said[name] = [text for kind, _title, text in BOXES if kind != "question"]
    pump(2)
    say(said=said, sent=[posts(s) for s in SERVERS], status=device("b2")["Status"], tip=cell("b2", d.COL["Status"]).toolTip())
    ''', FULL)
    assert out["sent"] == [[], []]
    for name, (text,) in out["said"].items():
        assert "b2: " in text and "its server (TG 1) is not in this client" in text, name
    # Not "Starting" for good, nor what another server says about it
    assert out["status"] == "Running" and "RETRY" not in out["tip"]


def test_the_devices_follow_a_server_that_was_added_again():
    """It has another number then."""
    out = run_devices('''
    d.bgp_table.item(line("a1", d.bgp_table), 6).setText("65099"); pump(.1)
    first = next(s for s in w.server_interfaces if s["address"] == SERVERS[0].url)
    first["tg_id"] = 2
    d.reload_devices_from_server(); pump(.3)
    say(places=[[one["device_id"], one["Interface"], card] for card, group in w.all_devices.items() for one in group])
    select("a1", d.bgp_table); d.apply_bgp_configurations(); told()
    say(sent=[[b["bgp_config"]["bgp_remote_asn"] for _, b in posts(s, "bgp/configure")] for s in SERVERS])
    ''', '''
    has(SERVERS[0], row("a1", bgp_config=BGP, protocols=["BGP"]), row("a3")); has(SERVERS[1], row("b2"))
    ''')
    assert sorted(out["places"]) == [["a1"] + ["TG 2 - ens1f0np0"] * 2, ["a3"] + ["TG 2 - ens1f0np0"] * 2,
                                     ["b2"] + ["TG 1 - ens1f0np0"] * 2]
    assert out["sent"] == [["65099"], []]
