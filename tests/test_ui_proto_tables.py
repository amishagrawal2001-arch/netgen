"""Small things in the tables of the Devices tab: the area 0.0.0.0, the dot of
preflight, and what another client changed."""
import pytest

pytest.importorskip("PyQt5")
from tests.devices_window import run_devices  # noqa: E402

HELP = '''
def refresh():
    d.reload_devices_from_server(); wait(lambda: not d._reload_running); pump(.3)
def type_in(table, id, column, text, row=0):
    table.item(line(id, table) + row, column).setText(text); pump(.2)
'''


def test_the_backbone_area_can_be_typed_into_the_ospf_table():
    out = run_devices(HELP + '''
area = lambda: [device("a1")["ospf_config"].get(f"area_id_{af}") for af in ("ipv4", "ipv6")]
shown = lambda: [r[2] for r in rows(d.ospf_table)]
type_in(d.ospf_table, "a1", 2, "0.0.0.0")
say(backbone=[area(), shown()], marks=device("a1").get("_needs_apply"))
type_in(d.ospf_table, "a1", 2, "0", 1)
say(short=[area(), shown()])
type_in(d.ospf_table, "a1", 2, "0.0.0.5"); type_in(d.ospf_table, "a1", 2, "")
say(empty=[area(), shown()], said=[b[2] for b in BOXES])
''', '''
has(SERVERS[0], row("a1", ospf_config=dict(OSPF, area_id="0.0.0.7", area_id_ipv4="0.0.0.7", area_id_ipv6="0.0.0.7",
                                          ipv4_enabled=True, ipv6_enabled=True), protocols=["OSPF"]))
''')
    assert out["backbone"] == [["0.0.0.0", "0.0.0.7"]] * 2 and "OSPF" in str(out["marks"])
    assert out["short"] == [["0.0.0.0", "0.0.0.0"]] * 2
    assert out["empty"] == [["0.0.0.5", "0.0.0.0"]] * 2         # and the user is told
    assert len(out["said"]) == 1 and "not a valid" in out["said"][0]


def test_the_dot_of_preflight_is_in_front_of_the_name():
    out = run_devices(HELP + '''
name = lambda id: cell(id, d.COL["Device Name"])
def look(id):
    icon = name(id).icon()
    dot = "" if icon.isNull() else icon.pixmap(24, 24).toImage().pixelColor(12, 12).name()
    return [name(id).text(), dot, name(id).toolTip()]
d._apply_preflight_dots({"a1": {"error": 1, "warning": 2}, "a2": {"warning": 1}, "a3": {"ok": 4}}); pump(.1)
say(dots={id: look(id) for id in ("a1", "a2", "a3", "a4")}, marks=[one.get("_needs_apply") for one in devices()])
d._apply_preflight_dots({"a1": {"ok": 1}}); pump(.1)
say(then={id: look(id) for id in ("a1", "a2")}, bar=w.statusBar().currentMessage())
# What is being typed into a name stays
d.devices_table.setCurrentItem(name("a1")); d.devices_table.editItem(name("a1")); pump(.1)
field = d.devices_table.viewport().findChild(QLineEdit); field.setText("half a na")
d._apply_preflight_dots({"a1": {"error": 1}}); pump(.1)
say(typed=field.text())
''', '''
from PyQt5.QtWidgets import QLineEdit
has(SERVERS[0], row("a1"), row("a2"), row("a3"), row("a4"))
''')
    assert out["dots"] == {"a1": ["a1", "#b91c1c", "Preflight: 1 error, 2 warnings"],
                           "a2": ["a2", "#b45309", "Preflight: 1 warning"],
                           "a3": ["a3", "#166534", "Preflight: clean"], "a4": ["a4", "", ""]}
    assert out["marks"] == [None] * 4
    assert out["then"] == {"a1": ["a1", "#166534", "Preflight: clean"], "a2": ["a2", "", ""]}
    assert "not valid" not in out["bar"]
    assert out["typed"] == "half a na"


def test_the_dot_is_on_the_device_of_the_server_that_was_asked():
    """Both servers have a leaf1. The error of one was shown on the other too."""
    out = run_devices(HELP + '''
def look():
    return {id: [not cell(id, 0).icon().isNull(), cell(id, 0).toolTip()] for id in ("a1", "b1")}
def pick(n):
    w.server_url = SERVERS[n].url
    d.preflight_bar.refresh(); wait(lambda: d.preflight_bar.current_by_device() == {"leaf1": FOUND[n]}); pump(.1)
pick(0); say(first=look(), names=[cell(id, 0).text() for id in ("a1", "b1")])
d.update_device_table(w.all_devices); pump(.1); say(drawn=look())
pick(1); say(second=look())
''', '''
FOUND = [{"error": 1}, {"ok": 1}]
for s, id, found in zip(SERVERS, ("a1", "b1"), FOUND):
    has(s, row(id, "leaf1"))
    s.answers["/api/preflight/check"] = {"summary": {}, "findings": [], "by_device": {"leaf1": found}}
''')
    assert out["names"] == ["leaf1", "leaf1"]
    assert out["first"] == out["drawn"] == {"a1": [True, "Preflight: 1 error"], "b1": [False, ""]}
    assert out["second"] == {"a1": [False, ""], "b1": [True, "Preflight: clean"]}


def test_what_another_client_changed_is_shown_after_a_refresh():
    """The old address stayed too, and the next Apply here sent it back."""
    out = run_devices(HELP + '''
KEYS = ("Device Name", "IPv4", "IPv4 Gateway", "VLAN", "MAC Address", "Loopback IPv4", "Loopback IPv6")
look = lambda id: [device(id)[key] for key in KEYS]
device("a2")["Loopback IPv6"] = "2001:db8:9::1"         # this one the server never told
type_in(d.devices_table, "a3", d.COL["IPv4"], "10.0.3.77")
theirs = dict(ipv4_address="10.0.9.1", ipv4_gateway="10.0.9.254", vlan="7", mac_address="02:00:00:00:00:99",
              loopback_ipv4="192.0.2.9")
second = row("a2", "second"); del second["loopback_ipv6"]
has(SERVERS[0], dict(row("a1", "spine", bgp_config=BGP, protocols=["BGP"]), **theirs), second, dict(row("a3", "third"), **theirs))
refresh()
say(a1=look("a1"), a2=look("a2"), a3=look("a3"), names=[r[0] for r in rows(d.devices_table)],
    cells=[cell("a1", d.COL[key]).text() for key in KEYS], bgp=d.bgp_table.item(0, 0).text(),
    marks=[one.get("_needs_apply") for one in devices()])
''', '''
has(SERVERS[0], row("a1", bgp_config=BGP, protocols=["BGP"]), row("a2"), row("a3"))
''')
    assert out["a1"] == out["cells"] == ["spine", "10.0.9.1", "10.0.9.254", "7", "02:00:00:00:00:99", "192.0.2.9", ""]
    assert out["a2"] == ["second", "10.0.2.1", "10.0.2.254", "0", "02:00:00:00:00:02", "", "2001:db8:9::1"]
    assert out["a3"][:2] == ["a3", "10.0.3.77"]         # changed here and not applied yet
    assert sorted(out["names"]) == ["a3", "second", "spine"] and out["bgp"] == "spine"
    assert [bool(mark) for mark in out["marks"]] == [False, False, True]


def test_an_address_applied_here_stays_after_a_refresh():
    out = run_devices(HELP + '''
type_in(d.devices_table, "a1", d.COL["IPv4"], "10.0.1.9")
select("a1"); d.apply_button.click(); told(); pump(.3)
has(SERVERS[0], row("a1", ipv4_address="10.0.1.9")); refresh()
say(now=device("a1")["IPv4"], marks=device("a1").get("_needs_apply"), sent=len(posts(SERVERS[0], "device/apply")))
''', 'has(SERVERS[0], row("a1"))')
    assert out["now"] == "10.0.1.9" and not out["marks"] and out["sent"] == 1


def test_the_dot_counts_the_findings_that_the_server_lists():
    out = run_devices(HELP + '''
w.server_url = SERVERS[0].url
d.preflight_bar.refresh(); wait(lambda: d.preflight_bar.current_by_device()); pump(.1)
say(tip=cell("a1", 0).toolTip(), pill=d.preflight_bar._error_pill.text())
''', '''
has(SERVERS[0], row("a1", "leaf1"))
found = [{"level": "error", "code": "A"}, {"level": "error", "code": "B"}, {"level": "warning", "code": "C"}]
SERVERS[0].answers["/api/preflight/check"] = {
    "summary": {"error": 2, "warning": 1}, "findings": found, "by_device": {"leaf1": found}}
''')
    assert out == dict(out, tip="Preflight: 2 errors, 1 warning", pill="● 2 errors")


def test_edit_bgp_with_several_neighbors():
    """It was refused: "Please provide a valid IPv4 neighbor address"."""
    out = run_devices(HELP + '''
from widgets.add_bgp_dialog import AddBgpDialog
def edit(neighbors, count_on=False):
    BOXES.clear(); e = AddBgpDialog(d, "leaf1", edit_mode=True); e.ipv6_enabled.setChecked(False)
    e.bgp_asn_input.setText("65001"); e.bgp_remote_asn_input.setText("65002")
    e.bgp_neighbor_ipv4_input.setText(neighbors); e.ipv4_increment_checkbox.setChecked(count_on)
    e.accept(); return [e.result(), e.get_values()["bgp_neighbor_ipv4"] if e.result() else "", [b[1] for b in BOXES]]
say(two=edit("10.0.0.2, 10.0.0.3"), bad=edit("10.0.0.2,10.0.0.300"), end=edit("10.0.0.2,"),
    counted=edit("10.0.0.2,10.0.0.3", True), one=edit("10.0.0.2"))
''', "")
    assert out["two"] == [1, "10.0.0.2,10.0.0.3", []] and out["one"] == [1, "10.0.0.2", []]
    assert out["bad"] == out["end"] == [0, "", ["Invalid IPv4 Neighbor IP"]]
    assert out["counted"] == [0, "", ["IPv4 Increment"]]


def test_a_live_event_without_a_server_opens_no_box():
    out = run_devices(HELP + '''
w.server_interfaces = []; BOXES.clear()
d.reload_devices_from_server(quiet=True); say(quiet=len(BOXES))
d.reload_devices_from_server(); say(asked=len(BOXES))
''', "")
    assert (out["quiet"], out["asked"]) == (0, 1)


def test_edit_isis_takes_both_rows_of_a_device():
    """They are one configuration: 'Please select only one ISIS configuration'."""
    out = run_devices('''
    from PyQt5.QtCore import QItemSelectionModel
    import widgets.add_isis_dialog as _isis
    OPENED = []
    _isis.AddIsisDialog.exec_ = lambda box: OPENED.append(box.windowTitle()) or box.Rejected
    t = d.isis_table

    def edit_isis(*ids):
        """The rows of these devices, then Edit."""
        del OPENED[:], BOXES[:]
        t.clearSelection()
        for r in range(t.rowCount()):
            if d._device_in_row(r, t) in ids:
                t.selectionModel().select(t.model().index(r, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)
        d.isis_handler.prompt_edit_isis()
        return [len(t.selectionModel().selectedRows()), len(OPENED), [box[2] for box in BOXES]]
    d.update_isis_table()
    say(one=edit_isis("a1"), two=edit_isis("a1", "a2"))
    ''', '''
    has(SERVERS[0], *[row(id, protocols=["IS-IS"], isis_config=ISIS) for id in ("a1", "a2")])
    ''')
    assert out["one"] == [2, 1, []]
    assert out["two"] == [4, 0, ["Please select the IS-IS rows of one device to edit."]]


def test_edit_ospf_asks_for_one_row():
    """It edited the first of the selected rows and did not say so."""
    out = run_devices('''
    from PyQt5.QtCore import QItemSelectionModel
    import widgets.add_ospf_dialog as _ospf
    OPENED = []
    _ospf.AddOspfDialog.exec_ = lambda box: OPENED.append(box.windowTitle()) or box.Rejected
    t = d.ospf_table

    def edit_ospf(*rows):
        del OPENED[:], BOXES[:]
        t.clearSelection()
        for r in rows:
            t.selectionModel().select(t.model().index(r, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)
        d.ospf_handler.prompt_edit_ospf()
        return [len(OPENED), [box[2] for box in BOXES]]
    d.update_ospf_table()
    say(rows=t.rowCount(), one=edit_ospf(1), two=edit_ospf(0, 1), devices=edit_ospf(0, 2))
    ''', '''
    has(SERVERS[0], *[row(id, protocols=["OSPF"], ospf_config=OSPF) for id in ("a1", "a2")])
    ''')
    assert out["rows"] == 4 and out["one"] == [1, []]
    assert out["two"] == out["devices"] == [0, ["Please select only one OSPF row to edit."]]
