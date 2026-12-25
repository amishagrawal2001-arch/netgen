"""Delete and Apply of a protocol ask the server beside the window: the row
says at once what is pending, and the answer of the server is told."""
import pytest

pytest.importorskip("PyQt5")
from tests.devices_window import run_devices  # noqa: E402

HELP = '''
from utils import devices_tab_background as background
d.dhcp_handler.refresh_dhcp_status = lambda *a, **k: None     # tells in the status bar too
LOG = []
def slow(server, path, answer, seconds=.6):
    """`path` takes a while; LOG says when a request came and when it was over."""
    def said(request):
        LOG.append(f"{path} begins")
        time.sleep(seconds)
        LOG.append(f"{path} ends")
        return answer
    server.answers[("POST", path)] = said
def bar():
    return w.statusBar().currentMessage()
def over():
    ok = wait(lambda: not background.busy())
    pump(.1)
    return ok
def results():
    return [box for box in BOXES if box[0] != "question"]
def shown(id, table):
    return " ".join(rows(table)[line(id, table)]) if line(id, table) is not None else None
'''
PROTOCOLS = pytest.mark.parametrize("protocol, table, path", [
    ("BGP", "bgp", "/api/bgp/cleanup"), ("OSPF", "ospf", "/api/ospf/cleanup"), ("IS-IS", "isis", "/api/isis/cleanup")])


def _setup(protocol, table, path):
    config = {"BGP": "BGP", "OSPF": "OSPF", "IS-IS": "ISIS"}[protocol]
    return (HELP + f'''
PATH, T = {path!r}, d.{table}_table
delete = d.delete_{table}_button.click
wait(lambda: line("a1", T) is not None and line("a2", T) is not None)
''', f'''
has(SERVERS[0], *(row(n, {table}_config=dict({config}, ipv6_enabled=False,
                      bgp_neighbor_ipv4="10.0.1.254", bgp_neighbor_ipv6=""), protocols=[{protocol!r}])
                  for n in ("a1", "a2")))
''')


@PROTOCOLS
def test_delete_does_not_wait_in_the_window(protocol, table, path):
    code, before = _setup(protocol, table, path)
    out = run_devices(code + '''
slow(SERVERS[0], PATH, {"status": "ok"})
select("a1", T)
IN_WINDOW.clear()
start = time.monotonic(); delete()
say(took=time.monotonic() - start, bar=bar(), row=shown("a1", T), early=results())
over()
say(box=results(), bar_after=bar(), waited=IN_WINDOW, sent=posts(SERVERS[0], PATH))
''', before)
    assert out["took"] < .5 and out["waited"] == []
    assert protocol in out["bar"] and "a1" in out["bar"] and out["bar_after"] == ""
    assert "Pending Removal" in out["row"] and out["early"] == []
    (kind, _, text), = out["box"]
    assert kind == "information" and "a1" in text and "from the server" in text and "Click" in text
    assert out["sent"] == [[path, {"device_id": "a1"}]]


@PROTOCOLS
def test_a_refused_delete_is_told_after_the_answer(protocol, table, path):
    """With several rows as one list, each with its own outcome."""
    code, before = _setup(protocol, table, path)
    out = run_devices(code + '''
SERVERS[0].answers[("POST", PATH)] = lambda r: (
    (500, {"error": "FRR does not answer"}) if r.body["device_id"] == "a1" else {"status": "ok"})
select("a1", T)
delete(); over()
say(one=results()[-1], row=shown("a1", T))
BOXES.clear()
one = dict(BGP, ipv6_enabled=False, bgp_neighbor_ipv4="10.0.1.254", bgp_neighbor_ipv6="")
device("a1").update(bgp_config=one, ospf_config=dict(OSPF), isis_config=dict(ISIS, ipv6_enabled=False))
d.update_bgp_table(); d.update_ospf_table(); d.update_isis_table()
T.selectAll()
delete(); over()
say(asked=[b for b in BOXES if b[0] == "question"], many=results())
''', before)
    kind, _, text = out["one"]
    assert kind == "warning" and "FRR does not answer" in text and "still be running" in text
    assert "Pending Removal" in out["row"]
    assert len(out["asked"]) == 1
    (kind, _, text), = out["many"]
    assert kind == "results" and "1 of 2 done" in text and "FRR does not answer" in text


@pytest.mark.parametrize("do, asks", [
    ('select("a1"); d.apply_selected_device_silent()', "/api/device/apply"),
    ('select("a1", T); d.apply_bgp_configurations()', "/api/device/bgp/configure"),
    ('select("a1", T); d.start_bgp_protocol()', "/api/device/bgp/start"),
    ('select("a1"); d.stop_selected_devices()', "/api/device/stop"),
    ('select("a1"); d.remove_selected_device()', "/api/device/cleanup"),
], ids=["device", "bgp", "start", "stop", "remove"])
def test_what_comes_after_a_delete_waits_for_it(do, asks):
    """BGP is deleted, added again and applied while the server still deletes:
    the Delete must not take the new BGP away."""
    code, before = _setup("BGP", "bgp", "/api/bgp/cleanup")
    out = run_devices(code + f"ASKS = {asks!r}" + '''
slow(SERVERS[0], PATH, {"status": "ok"}, 1)
slow(SERVERS[0], ASKS, {"status": "ok"}, 0)
select("a1", T)
delete()
d._update_device_protocol("a1", "BGP", dict(BGP, bgp_asn="65099"))
''' + do + '''
wait(lambda: ASKS + " ends" in LOG); over()
say(log=LOG, bgp=(device("a1") or {}).get("bgp_config", {}).get("bgp_asn"), boxes=results())
''', before)
    assert out["log"][:3] == ["/api/bgp/cleanup begins", "/api/bgp/cleanup ends", f"{asks} begins"]
    assert asks.endswith("/cleanup") or out["bgp"] == "65099"
    deleted = [text for _, _, text in out["boxes"] if "was removed from the server" in text]
    assert len(deleted) == 1 and "to finish" not in deleted[0]


def test_the_client_can_be_closed_while_a_server_deletes():
    code, before = _setup("OSPF", "ospf", "/api/ospf/cleanup")
    out = run_devices(code + '''
slow(SERVERS[0], PATH, {"status": "ok"}, 1)
select("a1", T); delete()
QMessageBox.exec_ = lambda box: QMessageBox.Save
w.close(); pump(1.5)
say(boxes=results(), saved=json.load(open(TMP + "/session.json"))["devices"])
''', before)
    assert out["boxes"] == [] and "_marked_for_removal" in str(out["saved"])


VXLAN = HELP + '''
T = d.vxlan_table
REMOVE = "/api/device/vxlan/remove"
def tunnel(vni, **more):
    return dict({"vni": vni, "local_ip": "10.0.1.1", "remote_peers": ["10.0.1.2"], "udp_port": 4789}, **more)
def of(id):
    return [t["vni"] for t in ((device(id) or {}).get("vxlan_config") or {}).get("tunnels", [])]
def vnis():
    return sorted(item.data(Qt.UserRole)["vni"] for r in range(T.rowCount()) if (item := T.item(r, 0)))
'''
TUNNELS = '''
from PyQt5.QtCore import Qt
def tunnel(vni):
    return {"vni": vni, "local_ip": "10.0.1.1", "remote_peers": ["10.0.1.2"], "udp_port": 4789}
has(SERVERS[0], row("a1", protocols=["VXLAN"], vxlan_config={"tunnels": [tunnel(100), tunnel(200), tunnel(300)]}))
'''


def test_vxlan_tunnels_are_deleted_beside_the_window():
    """200 is refused, 300 is changed here while the server deletes it: both
    stay. (The rows are found again: the table may be drawn anew meanwhile.)"""
    out = run_devices(VXLAN + '''
tab("VXLAN"); d.vxlan_handler.refresh_vxlan_table(); wait(lambda: T.rowCount() == 3)
def answer(r):
    time.sleep(.3)
    return (500, {"error": "vtep is busy"}) if r.body["vni"] == 200 else {"success": True}
SERVERS[0].answers[("POST", REMOVE)] = answer
T.selectAll()
IN_WINDOW.clear()
start = time.monotonic(); d.vxlan_handler.delete_selected_vxlan_tunnels()
say(took=time.monotonic() - start, bar=bar(), off=not d.delete_vxlan_button.isEnabled())
next(t for t in device("a1")["vxlan_config"]["tunnels"] if t["vni"] == 300)["remote_peers"] = ["10.0.1.9"]
T.sortItems(0)
over()
say(here=of("a1"), box=results(), on=d.delete_vxlan_button.isEnabled(), waited=IN_WINDOW,
    sent=[b["vni"] for _, b in posts(SERVERS[0], REMOVE)])
''', TUNNELS)
    assert out["took"] < .3 and out["waited"] == []
    assert "a1" in out["bar"] and out["off"] and out["on"]
    assert sorted(out["sent"]) == [100, 200, 300] and out["here"] == [200, 300]
    (kind, title, text), = out["box"]
    assert (kind, title) == ("warning", "Partial Success") and "vtep is busy" in text


def test_a_refresh_during_the_delete_does_not_keep_the_tunnel():
    """The server's copy has more keys than the tunnel as it was added here.
    300 is added again meanwhile, with the same values: that one stays."""
    out = run_devices(VXLAN + '''
device("a1")["vxlan_config"] = {"tunnels": [
    dict(tunnel(vni), bridge_svi_ip="10.0.9.1/24", vlan_id=7) for vni in (100, 200)]}
device("a2")["vxlan_config"] = {"tunnels": [tunnel(300)]}
tab("VXLAN"); d.vxlan_handler.refresh_vxlan_table(); wait(lambda: T.rowCount() == 3)
slow(SERVERS[0], REMOVE, {"success": True}, .4)
T.selectAll(); d.vxlan_handler.delete_selected_vxlan_tunnels()
pump(.1); d.reload_devices_from_server(quiet=True); wait(lambda: not d._reload_running)
say(copy=[t.get("vxlan_interface") for t in device("a1")["vxlan_config"]["tunnels"]], early=results())
_tab.AddVxlanDialog.exec_ = lambda box: box.Accepted
_tab.AddVxlanDialog.get_values = lambda box: tunnel(300)
select("a2"); d.prompt_add_vxlan()
over()
say(here=[of("a1"), of("a2")], protocols=device("a1")["protocols"], box=results(), marks=device("a2").get("_needs_apply"))
''', '''
from PyQt5.QtCore import Qt
def saved(vni, **more):
    return dict({"vni": vni, "local_ip": "10.0.1.1", "remote_peers": ["10.0.1.2"], "udp_port": 4789, "enabled": True,
                 "underlay_interface": "ens1f0np0", "vxlan_interface": f"vx{vni}-a1", "bridge_svi_subnet": ""}, **more)
has(SERVERS[0], row("a1", protocols=["VXLAN"], vxlan_config={"tunnels": [
        saved(vni, bridge_svi_ip="10.0.9.1/24", vlan_id=7) for vni in (100, 200)]}),
    row("a2", protocols=["VXLAN"], vxlan_config={"tunnels": [saved(300)]}))
''')
    assert out["copy"] == ["vx100-a1", "vx200-a1"] and out["early"] == []
    (kind, _, text), = out["box"]
    assert kind == "information" and "deleted 3" in text
    assert out["here"] == [[], [300]] and out["protocols"] == [] and out["marks"] == "VXLAN/300"


def test_apply_vxlan_reads_a_missing_config_beside_the_window():
    out = run_devices(VXLAN + '''
one = SERVERS[0].answers[f"{DEVICES}/a1"]
def read(r):
    time.sleep(.5); return one
SERVERS[0].answers[f"{DEVICES}/a1"] = read
device("a1").pop("vxlan_config", None)
T.clearSelection(); select("a1")
IN_WINDOW.clear()
start = time.monotonic(); d.apply_vxlan_configurations()
say(took=time.monotonic() - start, bar=bar(), off=not d.apply_vxlan_button.isEnabled())
told()
say(here=of("a1"), box=results(), on=d.apply_vxlan_button.isEnabled(), waited=IN_WINDOW,
    sent=[p for p, _ in posts(SERVERS[0], "/api/device/apply")])
''', TUNNELS)
    assert out["took"] < .3 and out["waited"] == [] and out["bar"]
    assert out["off"] and out["on"] and out["here"] == [100, 200, 300]
    assert out["sent"] == ["/api/device/apply"] and "1 succeeded" in out["box"][0][2]


def test_an_applied_ospf_is_read_back_beside_the_window():
    """What is typed while the saved config is read is not put back."""
    out = run_devices(HELP + '''
T = d.ospf_table
wait(lambda: line("a1", T) is not None)
one = SERVERS[0].answers[f"{DEVICES}/a1"]
READS = []
def read(r):
    READS.append(1); time.sleep(.5)
    return dict(one, ospf_config=dict(OSPF, hello_interval="7"))
SERVERS[0].answers[f"{DEVICES}/a1"] = read
IN_WINDOW.clear()
select("a1", T); d.apply_ospf_configurations()
told(); over()
say(hello=device("a1")["ospf_config"]["hello_interval"], waited=IN_WINDOW, box=results()[-1])
READS.clear(); BOXES.clear()
d.apply_ospf_configurations(); told()
edit("a1", lambda box: box.ospf_hello_interval_input.setText("9"))
over()
say(typed=device("a1")["ospf_config"]["hello_interval"], waited=IN_WINDOW)
''', '''
has(SERVERS[0], row("a1", ospf_config=OSPF, protocols=["OSPF"]))
''')
    assert out["waited"] == []
    assert out["hello"] == "7" and "applied" in out["box"][2]
    assert out["typed"] == "9"
