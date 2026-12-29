"""Refresh (F5) while a server is slow or silent: the window goes on, and what
is done meanwhile is not undone."""
import pytest

pytest.importorskip("PyQt5")
from tests.devices_window import run_devices  # noqa: E402

HELP = '''
from utils import devices_tab_background as background
d.dhcp_handler.refresh_dhcp_status = lambda *a, **k: None     # tells in the status bar too
ROWS = {n: SERVERS[n].answers[DEVICES] for n in (0, 1)}
def slow(n, seconds=1, answer=None):
    """Server n thinks before it answers; it answers what it had at the start."""
    def said(_r):
        rows = json.loads(json.dumps(ROWS[n])) if answer is None else answer
        time.sleep(seconds); return rows
    SERVERS[n].answers[DEVICES] = said
def asked(n):
    return sum(p == DEVICES for _, p, _ in SERVERS[n].asked)
def ids():
    return sorted(one["device_id"] for one in devices())
def bar():
    return w.statusBar().currentMessage()
d.device_db_snapshot._start_fetch = lambda *a: None     # it reads the same address
pump(.2); [s.asked.clear() for s in SERVERS]
'''
BOTH = '''
has(SERVERS[0], row("a1", bgp_config=BGP, protocols=["BGP"]))
has(SERVERS[1], row("b2"))
'''


def test_all_servers_are_asked_side_by_side():
    out = run_devices(HELP + '''
slow(0); slow(1)
ROWS[0]["devices"].append(row("a3")); ROWS[1]["devices"].append(row("b4"))
IN_WINDOW.clear()
start = time.monotonic(); d.reload_devices_from_server()
say(took=time.monotonic() - start, bar=bar())
d.reload_devices_from_server(); d.reload_devices_from_server()      # F5 again: one more round, afterwards
pump(.3); say(during=[asked(0), asked(1)])
wait(lambda: len(devices()) == 4); say(all=time.monotonic() - start, ids=ids())
wait(lambda: not background.busy()); pump(.2)
say(rounds=[asked(0), asked(1)], after=bar(), waited=IN_WINDOW)
''', BOTH)
    assert out["took"] < .3 and "2 servers" in out["bar"] and out["after"] == ""
    assert out["all"] < 1.8 and out["ids"] == ["a1", "a3", "b2", "b4"]
    assert out["during"] == [1, 1] and out["rounds"] == [2, 2] and out["waited"] == []


def test_it_says_which_server_did_not_answer():
    out = run_devices(HELP + '''
slow(1, .1, (500, {"error": "the database is locked"}))
ROWS[0]["devices"].append(row("a3"))
d.reload_devices_from_server()
wait(lambda: not background.busy())
say(ids=ids(), bar=bar())
d._on_sse_event("device_applied", {}); pump(.3)
w.statusBar().showMessage("Applied")
pump(.8)
say(rounds=asked(0), event=bar())
''', BOTH)
    assert out["ids"] == ["a1", "a3", "b2"]
    assert "TG 1" in out["bar"] and "the database is locked" in out["bar"]
    # What an event of the server brings is no news for the status bar
    assert out["rounds"] == 2 and out["event"] == "Applied"


def test_a_session_that_is_opened_meanwhile_gets_no_devices_of_the_former_servers():
    out = run_devices(HELP + '''
slow(0); slow(1)
other = TMP + "/other.json"
with open(other, "w") as f:
    json.dump({"servers": [{"tg_id": 0, "address": SERVERS[1].url, "interfaces": [], "online": True}],
               "streams": {}, "devices": {}}, f)
from PyQt5.QtWidgets import QFileDialog
QFileDialog.getOpenFileName = staticmethod(lambda *a, **k: (other, ""))
QMessageBox.exec_ = lambda box: QMessageBox.Discard
QTimer.singleShot(200, w.load_session_from)
d.reload_devices_from_server(); pump(.3)
wait(lambda: not background.busy()); pump(1.5)
say(here=[(one["device_id"], one["Interface"]) for one in devices()])
''', BOTH)
    assert ["a1", "TG 0 - ens1f0np0"] not in out["here"]
    assert all(card.startswith("TG 0") for _, card in out["here"])


def test_what_is_removed_or_deleted_meanwhile_does_not_come_back():
    out = run_devices(HELP + '''
slow(0)
SERVERS[0].answers[("POST", "/api/device/vxlan/remove")] = {"success": True}
SERVERS[0].answers[("POST", "/api/bgp/cleanup")] = {"status": "ok"}
def meanwhile():
    select("a5"); d.remove_selected_device()
    d.vxlan_handler.delete_selected_vxlan_tunnels()
    select("a1", d.bgp_table); d.bgp_handler.prompt_delete_bgp()
    QTimer.singleShot(200, d.apply_bgp_configurations)
T = d.vxlan_table; T.setRowCount(1); from PyQt5.QtWidgets import QTableWidgetItem; from PyQt5.QtCore import Qt
cell_ = QTableWidgetItem("a1"); cell_.setData(Qt.UserRole, {"device_id": "a1", "device_name": "a1", "vni": 100})
T.setItem(0, 0, cell_); T.selectRow(0)
QTimer.singleShot(100, meanwhile)
d.reload_devices_from_server(); pump(.5)
wait(lambda: not background.busy()); pump(.3)
say(ids=ids(), tunnel=device("a1").get("vxlan_config"), bgp=device("a1").get("bgp_config"),
    protocols=device("a1")["protocols"])
''', '''
has(SERVERS[0], row("a1", bgp_config=dict(BGP, bgp_neighbor_ipv4="10.0.1.254", bgp_neighbor_ipv6=""),
                    vxlan_config={"tunnels": [{"vni": 100}]}, protocols=["BGP", "VXLAN"]), row("a5"))
has(SERVERS[1])
''')
    assert out["ids"] == ["a1"]
    assert out["tunnel"] is None and out["bgp"] is None and out["protocols"] == []


def test_a_device_that_is_applied_meanwhile_stays():
    """The older answer does not have it. Its server has."""
    out = run_devices(HELP + '''
slow(0)
d.reload_devices_from_server(); pump(.3)
w.all_devices["TG 0 - ens1f0np0"].append({"device_id": "a3", "Device Name": "a3", "Interface": "TG 0 - ens1f0np0",
    "IPv4": "10.0.3.1", "protocols": [], "_is_new": True, "_needs_apply": True})
w.all_devices["TG 0 - ens1f0np0"].append({"device_id": "a4", "Device Name": "a4", "Interface": "TG 0 - ens1f0np0"})
d.update_device_table(w.all_devices)
select("a3"); d.apply_button.click()
say(applied=wait(lambda: device("a3")["_is_new"] is False), mark=device("a3")["_needs_apply"], early=d._reload_running)
wait(lambda: not background.busy()); pump(.3)
say(ids=ids(), shown=sorted(r[0] for r in rows(d.devices_table)))
d.reload_devices_from_server(); wait(lambda: not background.busy()); pump(.2)
say(later=ids())
''', BOTH)
    assert out["applied"] and not out["mark"] and out["early"]
    assert out["ids"] == out["shown"] == ["a1", "a3", "b2"]         # a4 is on no server
    assert out["later"] == ["a1", "b2"]                             # and now a3 is not either


@pytest.mark.parametrize("quiet", [True, False], ids=["event", "F5"])
def test_what_is_being_typed_into_a_cell_stays(quiet):
    out = run_devices(HELP + f"QUIET = {quiet}" + '''
slow(0, .5)
ROWS[1]["devices"].append(row("b4"))
name = cell("a1", d.COL["Device Name"])
d.devices_table.setCurrentItem(name); d.devices_table.editItem(name); pump(.1)
field = d.devices_table.viewport().findChild(QLineEdit); field.clear(); QTest.keyClicks(field, "new-na")
d.reload_devices_from_server(quiet=QUIET)
wait(lambda: not background.busy()); pump(.8)
say(typed=field.text())
d.reload_devices_from_server(quiet=True)        # one more change on a server
QTest.keyClicks(field, "me"); QTest.keyClick(field, Qt.Key_Return); pump(.1)
say(stored=device("a1")["Device Name"], shown=cell("a1", d.COL["Device Name"]).text())
say(new=wait(lambda: "b4" in ids()), still=device("a1")["Device Name"])
wait(lambda: not background.busy()); pump(.2); say(rounds=asked(0))
''', BOTH + "from PyQt5.QtWidgets import QLineEdit\nfrom PyQt5.QtCore import Qt")
    assert out["typed"] == "new-na"
    assert out["stored"] == out["shown"] == out["still"] == "new-name"
    assert out["new"] and out["rounds"] == 2


def test_a_refresh_during_that_of_an_event_is_told_too():
    out = run_devices(HELP + '''
slow(0, .6, (503, {"error": "the server is starting"}))
w.statusBar().showMessage("Applied")
d.reload_devices_from_server(quiet=True); pump(.2)
say(event=bar())
d.reload_devices_from_server(); say(at_once=bar())
d.reload_devices_from_server(quiet=True)
wait(lambda: asked(0) == 2); pump(.2); say(second=bar())
wait(lambda: not background.busy()); pump(.2)
say(after=bar(), rounds=asked(0))
''', BOTH)
    assert out["event"] == "Applied"
    assert out["at_once"] == out["second"] == "Refreshing the devices from 2 servers…"
    assert "Refresh failed for TG 0: the server is starting" in out["after"] and out["rounds"] == 2


def test_the_client_closes_during_a_refresh():
    out = run_devices(HELP + '''
import gc
slow(0, 6); slow(1, 6)
QMessageBox.exec_ = lambda box: QMessageBox.Save
start = time.monotonic()
QTimer.singleShot(0, d.reload_devices_from_server); QTimer.singleShot(200, w.close)
app.exec_()
say(took=time.monotonic() - start)
sys.stdout.flush()
del w, d; gc.collect(); sys.exit(0)
''', BOTH, timeout=20)
    assert out["took"] < 3


def test_an_empty_table_says_how_to_get_the_devices_of_a_server():
    out = run_devices(HELP + '''
from PyQt5.QtWidgets import QLabel, QMenu
w.all_devices.clear(); d.update_device_table()
hint = next(x for x in d.devices_table.findChildren(QLabel) if "F5" in x.text())
say(first=[len(devices()), hint.isVisibleTo(d.devices_table)])
QMenu.exec_ = lambda menu, *a: [one.trigger() for one in menu.actions() if "F5" in one.text()]
d._on_devices_table_context_menu(d.devices_table.rect().center())
wait(lambda: d.devices_table.rowCount() == 2); say(after=[ids(), hint.isVisibleTo(d.devices_table)])
''', '''
SERVERS[0].answers[DEVICES] = {"devices": [row("a1")]}; SERVERS[1].answers[DEVICES] = {"devices": [row("b2")]}
''')
    assert out["first"] == [0, True] and out["after"] == [["a1", "b2"], False]


def test_the_dhcp_table_follows_what_the_server_reports():
    """It said "Requesting" until somebody clicked Refresh."""
    out = run_devices('''
CHECK, STATUS = "/api/dhcp/monitor/force-check", "/api/device/dhcp/status"
one = {"device_id": "a1", "device_name": "a1", "mode": "client", "state": "Requesting", "interface": "ens1"}
SERVERS[0].answers[CHECK] = {}; SERVERS[0].answers[STATUS] = {"devices": [one]}
def count(path): return sum(p == path for _, p, _ in SERVERS[0].asked)
def shown(): return [d.dhcp_table.item(r, c).text() for r in range(d.dhcp_table.rowCount())
                     for c in range(d.dhcp_table.columnCount()) if d.dhcp_table.item(r, c)]
d.get_server_urls = lambda *a, **k: [w.server_interfaces[0]["address"]]
d.dhcp_subtab.isVisible = lambda: False
pump(.6); SERVERS[0].asked.clear()
d._on_sse_event("state_transition", {"protocol": "dhcp"}); pump(.8); say(hidden=count(STATUS))
d.dhcp_subtab.isVisible = lambda: True
d._on_sse_event("state_transition", {"protocol": "bgp"}); pump(.8); say(other=count(STATUS))
one["state"] = "Leased"
d._on_sse_event("state_transition", {"protocol": "bgp"}); d._on_sse_event("state_transition", {"protocol": "dhcp"})
wait(lambda: "Leased" in shown()); say(shown="Leased" in shown(), checks=count(CHECK))
''', 'has(SERVERS[0], row("a1"))')
    assert (out["hidden"], out["other"], out["shown"], out["checks"]) == (0, 0, True, 0)


@pytest.mark.parametrize("answer, told", [
    ('{"status": "restarted", "dhcp_state": "Leased"}', [[], "DHCP restarted: Leased"]),
    ('(403, {"code": "insufficient_role", "error": "Your login may not do this."})',
     [[["Restart Failed", "Your login may not do this."]], ""]),
    ('lambda r: r.connection.close() or 1 / 0',
     [[["Restart Failed", "DHCP was not restarted: could not reach the server."]], ""]),
])
def test_a_dhcp_restart_says_how_it_ended(answer, told):
    """Qt says "canceled" also when the progress window closes by itself: every
    result was thrown away."""
    out = run_devices(f'''
SERVERS[0].answers["/api/device/dhcp/restart"] = {answer}
d.dhcp_handler.refresh_dhcp_status = lambda *a, **k: None
d.dhcp_handler._populate_dhcp_table([dict(device_id="a1", device_name="a1", mode="client", state="Leased",
    interface="ens1", asked_server=SERVERS[0].url)], SERVERS[0].url)
d.dhcp_table.selectRow(0); BOXES.clear(); w.statusBar().clearMessage(); d.dhcp_handler.restart_dhcp_service(); pump(.2)
say(boxes=[b[1:] for b in BOXES], bar=w.statusBar().currentMessage())
''', 'has(SERVERS[0], row("a1"))')
    assert [out["boxes"], out["bar"]] == told
