"""What Refresh (F5) takes from the servers, and what it leaves alone."""
import pytest

pytest.importorskip("PyQt5")
from tests.devices_window import run_devices  # noqa: E402

HELP = '''
def refresh():
    asked = len(SERVERS[0].asked)
    d.reload_devices_from_server()
    wait(lambda: any(p == DEVICES for _, p, _ in SERVERS[0].asked[asked:])); pump(1)
def type_in(table, id, column, text, row=0):
    table.item(line(id, table) + row, column).setText(text); pump(.1)
'''
ONE = '''
has(SERVERS[0], row("a1", bgp_config=BGP, ospf_config=OSPF, isis_config=ISIS, protocols=["BGP", "OSPF", "IS-IS"]))
has(SERVERS[1])
'''


def test_an_edit_in_a_protocol_table_survives_until_it_is_applied():
    out = run_devices(HELP + '''
bgp = lambda: device("a1")["bgp_config"]
type_in(d.bgp_table, "a1", 6, "65099")
type_in(d.bgp_table, "a1", 3, "2001:db8:1::77", 2)      # the IPv6 neighbor
type_in(d.ospf_table, "a1", 2, "0.0.0.9")
refresh()
say(kept=[bgp()["bgp_remote_asn"], bgp()["bgp_neighbor_ipv6"], device("a1")["ospf_config"]["area_id_ipv4"]],
    shown=[r[6] for r in rows(d.bgp_table)])

# Apply of the IPv4 rows alone: the edit of the IPv6 neighbor is still to do
d.bgp_table.clearSelection(); d.bgp_table.selectRow(0); d.apply_bgp_configurations()
told(); pump(.3)
say(marks=device("a1").get("_needs_apply"), sent=posts(SERVERS[0], "bgp/configure")[0][1]["bgp_config"]["bgp_remote_asn"])
refresh()
say(still=[bgp()["bgp_neighbor_ipv6"], device("a1")["ospf_config"]["area_id_ipv4"]])

# Now all of it, and then the server is right again
for table, act in ((d.bgp_table, d.apply_bgp_configurations), (d.ospf_table, d.apply_ospf_configurations)):
    BOXES.clear(); table.clearSelection(); act()
    told(); pump(.3)
say(done=device("a1").get("_needs_apply"))
refresh()
say(servers=bgp()["bgp_remote_asn"])
''', ONE)
    assert out["kept"] == ["65099", "2001:db8:1::77", "0.0.0.9"]
    assert out["shown"] == ["65099"] * 3
    assert out["sent"] == "65099"
    assert out["marks"] == "BGP/ipv6 OSPF/ipv4"
    assert out["still"] == ["2001:db8:1::77", "0.0.0.9"]
    assert not out["done"] and out["servers"] == "65020"


def test_an_edit_while_its_apply_runs_is_still_to_do():
    out = run_devices(HELP + '''
type_in(d.bgp_table, "a1", 6, "65099")
def slow(_request):
    time.sleep(.8)
    return {"status": "ok"}
SERVERS[0].answers[("POST", "/api/device/bgp/configure")] = slow
d.apply_bgp_configurations(); wait(lambda: posts(SERVERS[0], "bgp/configure"))
type_in(d.bgp_table, "a1", 6, "65100")
told(); pump(.3)
refresh()
say(kept=device("a1")["bgp_config"]["bgp_remote_asn"], sent=posts(SERVERS[0], "bgp/configure")[0][1]["bgp_config"]["bgp_remote_asn"])
''', ONE)
    assert out["sent"] == "65099" and out["kept"] == "65100"


def test_the_protocol_tables_are_drawn_again_and_keep_the_selection():
    out = run_devices(HELP + '''
new = json.loads(json.dumps(SERVERS[0].answers[DEVICES]))
one = new["devices"][0]
one["bgp_config"]["bgp_remote_asn"] = "65044"; one["ospf_config"]["area_id_ipv4"] = "0.0.0.7"
one["isis_config"]["hello_interval"] = "33"; one["status"] = "Stopped"
d.bgp_table.clearSelection(); d.bgp_table.selectRow(1)
has(SERVERS[0], one); refresh()
say(bgp=[r[6] for r in rows(d.bgp_table)], ospf=rows(d.ospf_table)[0][2], isis=rows(d.isis_table)[0],
    selected=sorted({i.row() for i in d.bgp_table.selectedIndexes()}),
    status=device("a1")["Status"], tip=cell("a1", d.COL["Status"]).toolTip())
''', ONE)
    assert out["bgp"] == ["65044"] * 3 and out["ospf"] == "0.0.0.7" and "33" in out["isis"]
    assert out["selected"] == [1]
    assert out["status"] == "Stopped" and "Running" not in out["tip"]


def test_the_devices_of_a_silent_server_stay():
    out = run_devices(HELP + '''
def ids(): return sorted(one["device_id"] for one in devices())
SERVERS[1].answers[DEVICES] = (500, {"error": "the database is locked"})
has(SERVERS[0], row("a1")); refresh()
say(error=ids())
SERVERS[1].http.shutdown(); SERVERS[1].http.server_close(); refresh()
say(gone=ids(), rows=sorted(r[0] for r in rows(d.devices_table)))
''', '''
has(SERVERS[0], row("a1"), row("a3")); has(SERVERS[1], row("b2"))
''')
    # a3 is no longer on the server that did answer
    assert out["error"] == ["a1", "b2"] and out["gone"] == ["a1", "b2"]
    assert out["rows"] == ["a1", "b2"]


def test_a_device_with_an_edit_still_follows_the_status_of_its_server():
    out = run_devices(HELP + '''
new = json.loads(json.dumps(SERVERS[0].answers[DEVICES]))["devices"]
for one in new: one.update(status="Stopped", bgp_config=dict(BGP, bgp_hold_time="99"))
type_in(d.bgp_table, "a1", 6, "65099")
device("a4")["Status"] = "Starting"; device("a4")["_needs_apply"] = True
has(SERVERS[0], *new); refresh()
say(status=[device(i)["Status"] for i in ("a1", "a3", "a4")], tip=cell("a1", d.COL["Status"]).toolTip(),
    kept=[device("a1")["bgp_config"][k] for k in ("bgp_remote_asn", "bgp_hold_time")], mark=device("a1").get("_needs_apply"))
''', '''
has(SERVERS[0], *[row(i, bgp_config=BGP, protocols=["BGP"]) for i in ("a1", "a3", "a4")]); has(SERVERS[1])
''')
    assert out["status"] == ["Stopped", "Stopped", "Starting"] and out["tip"] == "Device Stopped"
    assert out["kept"] == ["65099", "30"] and out["mark"] == "BGP/ipv4"


def test_a_late_answer_does_not_bring_a_removed_device_back():
    out = run_devices(HELP + '''
before = SERVERS[0].answers[DEVICES]
def late(_request):
    time.sleep(1)
    return before
SERVERS[0].answers[DEVICES] = late
select("a1")
QTimer.singleShot(200, d.remove_selected_device)
d.reload_devices_from_server(); pump(.5)
say(said=[title for _, title, _ in BOXES], left=[one["device_id"] for one in devices()], rows=[r[0] for r in rows(d.devices_table)])
''', '''
has(SERVERS[0], row("a1"), row("a3")); has(SERVERS[1])
''')
    assert out["said"] == ["Confirm Device Removal", "Device Removed"]
    assert out["left"] == ["a3"] and out["rows"] == ["a3"]


def test_a_row_of_before_an_apply_is_outdated_also_after_an_edit_during_it():
    from utils.pending_apply import apply_begins, apply_ended, edited
    device = {}
    apply_begins(device)
    edited(device, "BGP")
    assert apply_ended(device, True) and device["_needs_apply"] and device["_applied_at"]


def test_a_device_follows_its_server_again_after_its_new_tunnels_are_deleted():
    out = run_devices(HELP + '''
box = _tab.AddVxlanDialog
box.exec_ = lambda self: self.Accepted
SERVERS[0].answers[("POST", "/api/device/vxlan/remove")] = {"success": True}
def add(vni, count):
    box.get_values = lambda self: dict(vni=vni, vlan_id=100, udp_port=4789, local_ip="10.0.1.1", remote_peers=["10.0.8.1"],
        increment=dict(enabled=count > 1, vni_increment=1, count=count))
    select("a1"); d.prompt_add_vxlan(); pump(.3)
def delete(vni):
    table = d.vxlan_table
    table.selectRow(next(r for r in range(table.rowCount()) if table.item(r, 0).data(Qt.UserRole)["vni"] == vni))
    d.vxlan_handler.delete_selected_vxlan_tunnels(); pump(.3)
    marks.append(device("a1").get("_needs_apply"))
marks = []
add(5000, 1); add(6000, 2); delete(5000); delete(6001); delete(6000)
has(SERVERS[0], row("a1", bgp_config=BGP, protocols=["BGP"])); refresh()
say(marks=marks, said=[title for kind, title, _ in BOXES if kind != "question"], shown=[r[0] for r in rows(d.bgp_table)])
''', 'has(SERVERS[0], row("a1")); has(SERVERS[1])')
    assert out["said"] == ["Success"] * 3
    assert out["marks"] == ["VXLAN/6000 VXLAN/6001", "VXLAN/6000", None]
    assert set(out["shown"]) == {"a1"}
