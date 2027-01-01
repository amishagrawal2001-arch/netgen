"""The rows of icons below the tables of the Streams and Devices tabs: each has
a picture of its own, and a click always does something that can be seen."""
import pathlib
import re

import pytest

pytest.importorskip("PyQt5")
from tests.devices_window import run_devices  # noqa: E402
from tests.ui_streams import run  # noqa: E402

REPO = pathlib.Path(__file__).resolve().parents[1]

PICTURES = """
def pictures(row):
    '''[tooltip, no picture, number of the picture] of each button in a row'''
    seen, found = [], []
    for b in row:
        picture = b.icon().pixmap(28, 28).toImage()
        if picture not in seen:
            seen.append(picture)
        found.append([b.toolTip(), b.icon().isNull(), seen.index(picture)])
    return found
"""
TABS = PICTURES + """
from PyQt5.QtWidgets import QTabWidget
main = next(t for t in w.findChildren(QTabWidget) if t.tabText(0) == "Streams")
main.setCurrentIndex(1)
TAB = d.findChildren(QTabWidget)[0]
def show(name):
    TAB.setCurrentIndex([TAB.tabText(n) for n in range(TAB.count())].index(name)); pump(.3)
def nothing(table):
    table.clearSelection(); table.setCurrentCell(-1, -1); del BOXES[:]
def said(button):
    button.click(); pump(.3); return [list(box[:3]) for box in BOXES]
"""
ALL = '''
has(SERVERS[0], row("a1", bgp_config=BGP, ospf_config=OSPF, isis_config=ISIS, protocols=["BGP", "OSPF", "ISIS"]),
    row("a2", ospf_config=OSPF, isis_config=ISIS, protocols=["OSPF", "ISIS"]))
SERVERS[0].answers["/api/bgp/pools"] = {"pools": []}
'''


def test_every_icon_that_the_client_asks_for_is_there():
    """One that is missing is an empty cell or button, without an error."""
    there = {file.name for file in (REPO / "resources" / "icons").iterdir()}
    missing = {(name, file.name) for folder in ("traffic_client", "widgets", "utils")
               for file in (REPO / folder).rglob("*.py")
               for name in re.findall(r"""["'/]([\w-]+\.png)["']""",
                                      file.read_text(encoding="utf-8"))
               if name not in there and re.search(
                   rf"""(icons/|load_icon\(|_btn\(\s*)["']?{re.escape(name)}""",
                   file.read_text(encoding="utf-8"))}
    assert not missing


def check(rows, names):
    assert set(rows) == set(names)
    for name, row in rows.items():
        assert len(row) > 3, name
        assert all(tip and not no_picture for tip, no_picture, _ in row), (name, row)
        same = [tip for tip, _, number in row if [n for *_, n in row].count(number) > 1]
        assert not same, (name, "have the same picture", same)


def test_no_two_icons_of_a_row_look_the_same():
    """Delete and Detach had the same cross, Ping and Start the same triangle."""
    out = run_devices(TABS + """
rows = {}
for n in range(TAB.count()):
    TAB.setCurrentIndex(n); pump(.2)
    rows[TAB.tabText(n)] = pictures([b for b in TAB.widget(n).findChildren(QPushButton) if b.isVisible() and b.width() < 200 and b.toolTip()])
say(rows=rows)
""", ALL)
    check(out["rows"], ["Devices", "BGP", "OSPF", "ISIS", "DHCP", "VXLAN"])


def test_the_icons_of_the_streams():
    out = run(PICTURES + """
row = [b for b in w.apply_stream_button.parent().findChildren(QPushButton)]
say(before=pictures(row), all_before=w.all_streams_toggle_btn.toolTip())
before = w.all_streams_toggle_btn.icon().pixmap(28, 28).toImage()
w.all_streams_toggle_btn.click(); pump(.3)
say(after=pictures(row), all_after=w.all_streams_toggle_btn.toolTip(),
    other=before != w.all_streams_toggle_btn.icon().pixmap(28, 28).toImage())
""")
    check({"before": out["before"], "after": out["after"]}, ["before", "after"])
    assert out["all_before"].startswith("Start All") and out["all_after"].startswith("Stop ALL")
    assert out["other"]


def test_start_all_is_back_when_the_streams_ended_by_themselves():
    """The icon still said Stop ALL, and a click on it started them all."""
    out = run("""
toggle = w.all_streams_toggle_btn
toggle.click(); pump(.3); say(started=toggle.toolTip())
# The made-up servers count nothing, so their streams have ended.
say(ended=wait(lambda: not any(s["status"] == "running" for l in w.streams.values() for s in l)))
say(after=wait(lambda: toggle.toolTip().startswith("Start All")), sent=[len(sent("start")), len(sent("stop"))])
""")
    assert out["started"].startswith("Stop ALL") and out["ended"] and out["after"]
    assert out["sent"][1] == 0


def test_apply_of_streams_says_what_it_did():
    """It did nothing that could be seen when there was nothing to send."""
    out = run("""
def apply(): w.statusBar().clearMessage(); w.apply_stream_button.click(); pump(.3); return w.statusBar().currentMessage()
def edited(sid): w._dirty_streams().add(sid)
say(nothing=apply()); edited("a1"); say(stopped=apply())
T.selectRow(row("a1")); w.start_stream_button.click(); pump(.3); edited("a1"); say(running=apply(), sent=sent("restart"))
""")
    assert out["nothing"] == "Nothing to apply: no stream was edited and none runs."
    assert out["stopped"].startswith("The edits of 1 stream are kept.")
    assert out["running"] == "Applied: 1 stream restarted."
    assert out["sent"] == [[0, ["a1"]]]


def test_refresh_of_vxlan_asks_the_server():
    """It ended with an error that only the log had."""
    out = run_devices(TABS + """
show("VXLAN"); pump(.5); SERVERS[0].asked.clear(); w.statusBar().clearMessage()
icon, = [b for b in TAB.currentWidget().findChildren(QPushButton) if b.toolTip() == "Refresh VXLAN Status"]
icon.click(); there = wait(lambda: any(path == DEVICES for _, path, _ in SERVERS[0].asked)); wait(lambda: w.statusBar().currentMessage())
say(there=there, bar=w.statusBar().currentMessage(), rows=d.vxlan_table.rowCount())
SERVERS[0].answers[DEVICES] = (500, {"error": "no database"}); w.statusBar().clearMessage()
icon.click(); wait(lambda: w.statusBar().currentMessage()); say(away=w.statusBar().currentMessage())
""", '''
has(SERVERS[0], row("a1", vxlan_config=dict(enabled=True, vni="100", local_ip="10.0.1.1", remote_peers=["10.0.9.9"])))
''')
    assert out["there"] and out["bar"] == "1 VXLAN tunnel read from the servers."
    assert out["away"] == "No answer from TG 0, so its VXLAN tunnels are not fresh."
    assert out["rows"] == 1


def test_edit_device_says_which_one():
    """Only the first one is edited when several are selected."""
    out = run_devices(TABS + """
def title(*ids):
    d.devices_table.clearSelection(); titles = []
    for one in ids:
        d.devices_table.selectionModel().select(d.devices_table.model().index(line(one), 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)
    def shown(box): titles.append(box.windowTitle()); return box.Rejected
    _tab.AddDeviceDialog.exec_ = shown; d.edit_button.click(); pump(.2); return titles
from PyQt5.QtCore import QItemSelectionModel
say(one=title("a2"), several=title("a1", "a2"))
""", ALL)
    assert out["one"] == ["Edit Device - a2"]
    assert out["several"] == ["Edit Device - a1 (first of 2 selected)"]


def test_apply_without_a_device_says_so():
    out = run_devices(TABS + """
nothing(d.devices_table); say(boxes=said(d.apply_button), posts=posts(SERVERS[0]))
""", ALL)
    (kind, title, text), = out["boxes"]
    assert title == "No Selection" and "apply" in text and not out["posts"]


def test_route_pools_without_a_selection_are_for_all_rows_that_are_shown():
    """The first click only selected the rows and did nothing else."""
    out = run_devices(TABS + """
import utils.devices_tab_bgp as _bgp, utils.devices_tab_ospf as _ospf, utils.devices_tab_isis as _isis
def chosen(table): return sorted({i.row() for i in table.selectedItems()})
def look(name, module, table, *icons):
    found = []
    module.with_route_pools = lambda tab, t, go_on: found.append(chosen(t))
    show(name); nothing(table); before = table.rowCount()
    table.setRowHidden(before - 1, True)
    icons[0].click(); pump(.2)
    for icon in icons[1:]:
        nothing(table); found.append([said(icon), chosen(table)])
    table.setRowHidden(before - 1, False)
    table.setRowCount(0); del BOXES[:]; icons[0].click(); pump(.1)
    say(**{name: [before, found, [list(b[:3]) for b in BOXES]]})
look("BGP", _bgp, d.bgp_table, d.attach_route_pools_button)
look("OSPF", _ospf, d.ospf_table, d.attach_ospf_route_pools_button, d.detach_ospf_route_pools_button)
look("ISIS", _isis, d.isis_table, d.attach_isis_route_pools_button, d.detach_isis_route_pools_button)
""", ALL)
    for name in ("BGP", "OSPF", "ISIS"):
        count, found, empty = out[name]
        assert count > 1, name
        assert found[0] == list(range(count - 1)), (name, "not the hidden row")
        if name != "BGP":
            boxes, chosen = found[1]
            assert boxes and "Route Pools" in boxes[0][1] and chosen == found[0]
        (_, title, text), = empty
        assert title == "Route Pools" and "No device in this table" in text


PICK = """
asked, ANSWER = [], [None]
def pick(parent, title, label, names, current, editable):
    asked.append([title, list(names), current]); name = ANSWER[0]
    return (names[current] if name is None else name, name is not False)
QInputDialog.getItem = staticmethod(pick)
from widgets.add_bgp_dialog import AddBgpDialog
from widgets.add_ospf_dialog import AddOspfDialog
from widgets.add_isis_dialog import AddIsisDialog
opened = []
def shown(box): opened.append(box.windowTitle()); return box.Rejected
for one in (AddBgpDialog, AddOspfDialog, AddIsisDialog, _tab.AddBgpDialog, _tab.AddVxlanDialog): one.exec_ = shown
"""


def test_add_of_a_protocol_asks_for_the_device():
    """It only said: click a device in the other tab first."""
    out = run_devices(TABS + PICK + """
ICONS = (("BGP", d.add_bgp_button), ("OSPF", d.add_ospf_button), ("ISIS", d.add_isis_button), ("VXLAN", d.add_vxlan_button))
for name, icon in ICONS:
    show(name); nothing(d.devices_table); icon.click(); pump(.1)
say(asked=asked[:], opened=opened[:], kept=len(d.devices_table.selectedItems()))
del asked[:], opened[:]; ANSWER[0] = False; d.add_bgp_button.click(); say(cancel=[len(asked), opened[:]])
select("a1"); d.add_bgp_button.click(); say(selected=[len(asked), opened[:]])
d.devices_table.clearSelection(); d.devices_table.setRowCount(0); del BOXES[:], opened[:]
d.add_bgp_button.click(); say(empty=[len(asked), opened, [list(b[:3]) for b in BOXES]])
""", ALL)
    titles = [title for title, _names, _current in out["asked"]]
    assert titles == ["Add BGP", "Add OSPF", "Add IS-IS", "Add VXLAN"]
    bgp, ospf = out["asked"][0], out["asked"][1]
    assert [name.split(",")[0] for name in bgp[1]] == ["a1", "a2"]
    assert bgp[1][0].endswith("(has BGP)") and bgp[2] == 1          # the one without BGP
    assert all(name.endswith("(has OSPF)") for name in ospf[1]) and ospf[2] == 0
    assert [title.rsplit(" - ")[-1] for title in out["opened"]] == ["a2", "a1", "a1", "a1"]
    assert out["kept"] == 0 and out["cancel"] == [1, []]
    assert out["selected"][0] == 1 and out["selected"][1][0].endswith("a1")
    assert out["empty"][0] == 1 and "no device yet" in out["empty"][2][0][2]


MENU = """
from utils.devices_tab_icons import menu_text
MENUS = []
def popup(press=None):
    def run(menu, *a):
        MENUS.append([a.text() for a in menu.actions() if a.text()])
        assert all(not a.icon().isNull() for a in menu.actions() if a.text() and "(F5)" not in a.text())
        for a in menu.actions():
            if a.text() == press: a.trigger()
    QMenu.exec_ = run
def right(table, line, press=None):
    popup(press); at = table.visualItemRect(table.item(line, 0)).center() if line is not None else QPoint(5, table.viewport().height() - 3)
    table.customContextMenuRequested.emit(at); pump(.2); return MENUS[-1]
def lines(table): return sorted({i.row() for i in table.selectedIndexes()})
"""
EVERY = '''
VX = lambda vni, **more: dict(dict(vni=vni, local_ip="10.0.1.1", remote_peers=["10.0.9.9"], udp_port=4789), **more)
has(SERVERS[0], row("a1", bgp_config=BGP, ospf_config=OSPF, isis_config=ISIS, protocols=["BGP", "OSPF", "ISIS", "VXLAN"],
        vxlan_config={"tunnels": [VX(100), VX(200, vlan_id=7, bridge_svi_ip="10.0.9.1", bridge_svi_subnet="24", vxlan_interface="vx200-a1")]}),
    row("a3", dhcp_config=dict(mode="server", pool_names=["p1"]), dhcp_mode="server", protocols=["DHCP"]))
has(SERVERS[1], row("b2", bgp_config=BGP, ospf_config=OSPF, isis_config=ISIS, protocols=["BGP", "OSPF", "ISIS"]))
SERVERS[0].answers["/api/dhcp/monitor/force-check"] = {}
SERVERS[0].answers["/api/device/dhcp/status"] = {"devices": [dict(device_id="a3", device_name="a3", interface="ens1f0np0",
    vlan=0, mode="server", state="Running", pool_names=["p1"])]}
for s in SERVERS:
    for one in ("bgp", "ospf", "isis"): s.answers[("POST", f"/api/{one}/monitor/force-check")] = {}
    for one in ("a1", "b2"): s.answers[f"/api/bgp/status/{one}"] = {}
'''


def test_a_right_click_has_what_the_icons_do():
    """The menus had three of them, and an error was in nobody's sight."""
    out = run_devices(TABS + MENU + """
found = {}
for name in ("BGP", "OSPF", "ISIS", "DHCP", "VXLAN"):
    show(name); page = TAB.currentWidget(); table = page.findChildren(QTableWidget)[0]
    wait(lambda: table.rowCount())
    icons = [menu_text(b) for b in page.findChildren(QPushButton) if b.isVisible() and b.toolTip() and b.width() < 200]
    nothing(table); right(table, 0); one = lines(table)
    table.selectAll(); right(table, 0); every = lines(table)
    nothing(table); right(table, None); none = lines(table)
    clicked = []
    for b in page.findChildren(QPushButton):
        b.blockSignals(False); b.clicked.disconnect(); b.clicked.connect(lambda _on, b=b: clicked.append(menu_text(b)))
    for text in MENUS[-1]: right(table, 0, text)
    found[name] = [icons, MENUS[-1], clicked, one, every == list(range(table.rowCount())), none]
say(found=found)
""", EVERY)
    for name, (icons, menu, clicked, one, every, none) in out["found"].items():
        assert len(menu) > 4 and sorted(menu) == sorted(icons), name
        assert clicked == menu, name
        assert one == [0] and every and none == [], name
    assert {"Edit VXLAN Tunnel", "EVPN Type-2 bulk inject"} <= set(out["found"]["VXLAN"][1])
    assert {"Detach Route Pools", "Start BGP", "Stop BGP"} <= set(out["found"]["BGP"][1])
    assert "Detach Pools" in out["found"]["DHCP"][1]


def test_the_menu_of_the_devices_has_start_stop_and_ping():
    out = run_devices(TABS + MENU + """
show("Devices"); right(d.devices_table, line("a1"), "Stop"); wait(lambda: posts(SERVERS[0])); pump(.3)
say(menu=MENUS[-1], sent=[path for path, _ in posts(SERVERS[0])], other=posts(SERVERS[1]))
""", EVERY)
    assert ["Apply selected", "Edit", "Bulk-Edit", "Start", "Stop", "Ping Test", "Refresh ARP Status",
            "Copy", "Paste", "Delete"] == out["menu"][:10]
    assert "/api/device/stop" in out["sent"] and out["other"] == []


def test_the_menu_of_a_port():
    out = run(MENU + """
tree = w.server_tree; tree.topLevelItem(1).setExpanded(True); pump(.2)
port = tree.topLevelItem(1).child(0)
def on(item, press=None):
    popup(press); BOXES.clear(); tree.clearSelection()
    def run(menu, *a):
        MENUS.append([a.text() for a in menu.actions() if a.text()])
        [a.trigger() for a in menu.actions() if a.text() == press]
    QMenu.exec_ = run
    w._on_server_tree_context_menu(tree.visualItemRect(item).center()); pump(.2)
    return [MENUS[-1], [list(b[:3]) for b in BOXES], [i.text(0) for i in tree.selectedItems()]]
name = port.text(0)
say(reset=on(port, "Reset Interface..."), name=name, sent=[a[1] for s in SERVERS for a in s.asked if "reset" in a[1]])
""")
    menu, boxes, selected = out["reset"]
    assert menu[-2:] == ["Reset Interface...", "Delete Port from List"]
    assert boxes[0][1] == "Confirm Interface Reset" and out["name"] in boxes[0][2]
    assert selected == [out["name"]]


def test_refresh_asks_every_server_and_says_how_it_went():
    """Only one server was asked, and a failure was only in the log."""
    out = run_devices(TABS + """
def checks(): return [[path for _, path, _ in s.asked if "force-check" in path or "/bgp/status/" in path] for s in SERVERS]
def press(icon, table, *rows):
    nothing(table); [table.selectRow(r) for r in rows]; [s.asked.clear() for s in SERVERS]
    start = time.monotonic(); icon.click(); took, grey, doing = time.monotonic() - start, not icon.isEnabled(), w.statusBar().currentMessage()
    wait(icon.isEnabled); return [took < .3 and grey, doing, checks(), w.statusBar().currentMessage()]
for name, key, icon, table in (("BGP", "bgp", d.bgp_refresh_button, d.bgp_table), ("OSPF", "ospf", d.ospf_refresh_button, d.ospf_table),
                               ("ISIS", "isis", d.isis_refresh_button, d.isis_table)):
    show(name); wait(lambda: table.rowCount() > 1)
    def slow(_r): time.sleep(.5); return {}
    path = ("POST", f"/api/{key}/monitor/force-check")
    SERVERS[0].answers[path] = slow; good = press(icon, table)
    SERVERS[1].answers[path] = (500, {"error": "the monitor is off"}); bad = press(icon, table)
    say(**{key: [good, bad, press(icon, table, line("b2", table))]})
d.bgp_table.setRowCount(0); SERVERS[0].asked.clear()
""", EVERY)
    for key, name in (("bgp", "BGP"), ("ospf", "OSPF"), ("isis", "IS-IS")):
        good, bad, one = out[key]
        check = f"/api/{key}/monitor/force-check"
        assert good == [True, f"Checking {name}…", [[check], [check]], f"{name} status of 2 devices checked."]
        assert bad[3] == (f"No fresh {name} status from TG 1: the monitor is off. "
                          f"The table shows the last known state.")
        assert one[2] == [[], ["/api/bgp/status/b2" if key == "bgp" else check]]


def test_bgp_can_detach_its_route_pools():
    out = run_devices(TABS + """
show("BGP"); wait(lambda: d.bgp_table.rowCount()); icon = d.detach_route_pools_button
def pools(): return [device(one)["bgp_config"]["route_pools"] for one in ("a1", "b2")]
def press(answer):
    nothing(d.bgp_table); QMessageBox.question = staticmethod(lambda _p, title, text, *a: BOXES.append(("question", title, text)) or answer); icon.click(); pump(.3); return [list(b[:3]) for b in BOXES]
say(no=press(QMessageBox.No), kept=pools(), marks0=device("a1").get("_needs_apply"))
say(yes=press(QMessageBox.Yes), gone=pools(), marks=[device("a1")["_needs_apply"], device("b2")["_needs_apply"]])
say(again=press(QMessageBox.Yes))
""", EVERY)
    (_, title, text), = out["no"]
    assert title == "Detach Route Pools" and "2 BGP neighbors" in text
    assert "a1, neighbor 10.0.1.254: pool1" in text and "b2, neighbor 10.0.1.254: pool1" in text
    assert out["kept"] == [{"10.0.1.254": ["pool1"]}] * 2 and not out["marks0"]
    assert out["gone"] == [{"10.0.1.254": []}] * 2 and out["marks"] == ["BGP/ipv4"] * 2
    assert "Apply BGP" in out["yes"][1][2] and out["again"][0][1] == "No Route Pools"


def test_a_vxlan_tunnel_can_be_edited():
    """Edit Device has the first one of a device only; the second had to be
    deleted and added again."""
    out = run_devices(TABS + """
show("VXLAN"); T = d.vxlan_table; wait(lambda: T.rowCount() == 2)
seen = []
def box(change, answer=1):
    def shown(box):
        seen.append([box.windowTitle(), box.vni_input.text(), box.vni_input.isReadOnly(), box.vlan_id_input.text(),
                     box.bridge_svi_ip_input.text(), box.remote_endpoint_input.text(), box.increment_group.isHidden()])
        change(box); return answer
    _tab.AddVxlanDialog.exec_ = shown
def tunnel(): return device("a1")["vxlan_config"]["tunnels"]
line200 = next(r for r in range(2) if T.item(r, d.VXLAN_COL["VNI"]).text() == "200")
before = json.loads(json.dumps(tunnel()))
nothing(T); say(none=said(d.edit_vxlan_button)); T.selectAll(); del BOXES[:]; say(two=said(d.edit_vxlan_button))
box(lambda b: None); T.clearSelection(); T.selectRow(line200); d.edit_vxlan_button.click(); pump(.2)
say(same=tunnel() == before, mark0=device("a1").get("_needs_apply"), bar0=w.statusBar().currentMessage())
def change(b): b.remote_endpoint_input.setText("10.0.9.8, 10.0.9.7"); b.vlan_id_input.clear()
box(change, 0); T.selectRow(line200); T.doubleClicked.emit(T.model().index(line200, 0)); say(cancel=tunnel() == before)
box(change); T.doubleClicked.emit(T.model().index(line200, 0)); pump(.3)
say(seen=seen, now=tunnel(), first=tunnel()[0] == before[0], mark=device("a1")["_needs_apply"], bar=w.statusBar().currentMessage(),
    shown=[T.item(r, d.VXLAN_COL["Remote Endpoint(s)"]).text() for r in range(T.rowCount())])
T.selectRow(line200); d.apply_vxlan_button.click()
wait(lambda: any("apply" in path for path, _ in posts(SERVERS[0])))
say(sent=[body.get("vxlan_config") for path, body in posts(SERVERS[0]) if "apply" in path])
""", EVERY)
    assert "Select the tunnel" in out["none"][0][2] and "one at a time" in out["two"][0][2]
    assert out["same"] and not out["mark0"] and out["bar0"] == "The tunnel was not changed."
    assert out["seen"][0] == ["Edit VXLAN Configuration - a1", "200", True, "7", "10.0.9.1/24", "10.0.9.9", True]
    assert out["cancel"] and out["first"] and out["mark"] == "VXLAN/200" and "Apply it" in out["bar"]
    second = out["now"][1]
    assert second["remote_peers"] == ["10.0.9.8", "10.0.9.7"] and "vlan_id" not in second
    assert second["vxlan_interface"] == "vx200-a1" and second["bridge_svi_ip"] == "10.0.9.1/24"
    assert "10.0.9.8, 10.0.9.7" in out["shown"]
    sent = {str(one["vni"]): one for one in out["sent"][0]["tunnels"]}
    assert sent["200"]["remote_peers"] == ["10.0.9.8", "10.0.9.7"] and sent["100"]["remote_peers"] == ["10.0.9.9"]


def test_refresh_arp_without_a_selection_is_for_all():
    out = run_devices(TABS + """
for s in SERVERS: s.answers[("POST", "/api/arp/monitor/force-check")] = {}
show("Devices"); nothing(d.devices_table); [s.asked.clear() for s in SERVERS]; d.arp_button.click(); wait(d.arp_button.isEnabled)
say(boxes=BOXES, asked=[sum("arp/monitor/force-check" in p for _, p, _ in s.asked) for s in SERVERS], bar=w.statusBar().currentMessage())
d.devices_table.setRowCount(0); d.arp_button.click(); say(empty=[list(b[:3]) for b in BOXES])
""", EVERY)
    assert out["boxes"] == [] and out["asked"] == [1, 1] and out["bar"] == "ARP of 3 devices checked."
    assert "no device in this table" in out["empty"][0][2]


def test_detach_of_the_dhcp_pools_has_an_icon():
    """Only the Delete key and the menu had it."""
    out = run_devices(TABS + """
show("DHCP"); wait(lambda: d.dhcp_table.rowCount()); nothing(d.dhcp_table); say(none=said(d.dhcp_detach_button))
TOLD = []
_tab.MultiDeviceResultsDialog.__init__ = lambda box, title, text, lines, parent: (QDialog.__init__(box), TOLD.append([title, text, lines]))[0]
_tab.MultiDeviceResultsDialog.exec_ = lambda box: 0
PATH = ("POST", "/api/device/dhcp/server/attach_pools"); SERVERS[0].answers[PATH] = (500, {"error": "dnsmasq is missing"})
del BOXES[:]; d.dhcp_table.selectRow(0); say(one=said(d.dhcp_detach_button)); wait(lambda: TOLD); say(told=TOLD)
""", EVERY)
    assert out["none"][0][1] == "Select Device" and out["one"][0][1] == "Detach DHCP Pools"
    assert out["told"] == [["DHCP Detach Failed", "Detach failed for device a3", ["❌ a3: dnsmasq is missing"]]]


def test_refresh_of_dhcp_says_how_it_went():
    """A server that did not look itself was in the log only."""
    out = run_devices(TABS + """
show("DHCP"); wait(lambda: d.dhcp_table.rowCount()); bar = w.statusBar(); said_ = []
icon = [b for b in TAB.currentWidget().findChildren(QPushButton) if b.text().strip() == "Refresh"][0]
for answer in ({}, (500, {"error": "the monitor is off"})):
    SERVERS[0].answers["/api/dhcp/monitor/force-check"] = answer
    wait(lambda: not d.dhcp_handler._dhcp_refresh_in_flight); bar.clearMessage()
    icon.click(); wait(lambda: "DHCP status" in bar.currentMessage()); said_.append(bar.currentMessage())
say(said=said_)
""", EVERY)
    assert out["said"] == ["DHCP status of 1 device checked.",
                           "No fresh DHCP status from TG 0: the monitor is off. The table shows the last known state."]


def test_copy_of_streams_says_what_it_did():
    from tests.ui_streams import run
    out = run("""
said_ = []
for rows in (1, 2):
    T.clearSelection(); T.selectRow(0)
    if rows == 2: T.selectAll()
    w.copy_selected_stream(); said_.append(w.statusBar().currentMessage())
say(said=said_, rows=T.rowCount())
""")
    assert out["said"] == ["1 stream copied. Paste asks for the ports.",
                           f"{out['rows']} streams copied. Paste asks for the ports."]


def test_stop_is_a_square_in_the_menus_too():
    """Its white square was painted over: a menu showed a plain black circle."""
    out = run_devices("""
from PyQt5.QtWidgets import QMenu
from utils.devices_tab_icons import menu_icon
picture = menu_icon(QMenu(w), d.stop_device_button.icon()).pixmap(64, 64).toImage()
say(middle=picture.pixelColor(picture.width() // 2, picture.height() // 2).alpha(),
    rim=picture.pixelColor(picture.width() // 2, picture.height() // 8).alpha())
""", "")
    assert out["middle"] < 20 and out["rim"] > 200
