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
icon.click(); there = wait(lambda: any(path == DEVICES for _, path, _ in SERVERS[0].asked))
say(there=there, bar=w.statusBar().currentMessage(), rows=d.vxlan_table.rowCount())
""", '''
has(SERVERS[0], row("a1", vxlan_config=dict(enabled=True, vni="100", local_ip="10.0.1.1", remote_peers=["10.0.9.9"])))
''')
    assert out["there"] and "went wrong" not in out["bar"]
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


def test_add_of_a_protocol_says_where_to_click():
    out = run_devices(TABS + """
boxes = {}
for name, icon in (("BGP", d.add_bgp_button), ("OSPF", d.add_ospf_button), ("ISIS", d.add_isis_button), ("VXLAN", d.add_vxlan_button)):
    show(name); nothing(d.devices_table); boxes[name] = said(icon)
say(boxes=boxes)
""", ALL)
    for name, ((_, title, text),) in out["boxes"].items():
        assert "Devices tab first" in text, name
