"""The buttons below the list of servers and ports: Add Ports, Delete Port,
Reset Interface and Refresh Interface List. (The console of a server has its
own file, and so has the rest of Reset.)"""
import pytest

pytest.importorskip("PyQt5")
from tests.ui_streams import UNTICKED, run  # noqa: E402

HELP = """
tree = w.server_tree
server = tree.topLevelItem
def names(n): return [server(n).child(i).text(0) for i in range(server(n).childCount())]
def picked(): return sorted((i.parent() or i).data(0, Qt.UserRole) + (" " + i.text(0) if i.parent() else "") for i in tree.selectedItems())
def select(*items):
    tree.clearSelection()
    for item in items:
        item.setSelected(True)
    pump(.3)
def press(button, window=None):
    '''What it said in boxes; ``window`` gets the window that it opens'''
    del BOXES[:]
    if window:
        QTimer.singleShot(300, lambda: window(QApplication.activeModalWidget()))
    button.click(); wait(w.refresh_interface_button.isEnabled); pump(.3)
    return [list(box[1:]) for box in BOXES]
def note(): return w.statusBar().currentMessage()
def gives(n, *ports): SERVERS[n].answers["/api/interfaces"] = [port(p) for p in ports]
"""


def test_each_button_has_an_icon_and_says_what_it_does():
    out = run(HELP + """
bar = w.refresh_interface_button.parent()
say(row=[[b.toolTip(), b.icon().isNull(), b.icon().pixmap(14, 14).toImage() == w.refresh_interface_button.icon().pixmap(14, 14).toImage()]
         for b in bar.findChildren(QPushButton)])
""")
    tips = [tip for tip, *_ in out["row"]]
    for tip, begin in zip(tips, ("Add Ports", "Delete Port", "Reset Interface",
                                 "Refresh Interface List", "Open Server Console"), strict=True):
        assert tip.startswith(begin) and len(tip) > len(begin) + 5
    assert not any(missing for _, missing, _ in out["row"])
    assert [same for *_, same in out["row"]] == [False, False, False, True, False]


def test_refresh_keeps_the_list_and_what_is_selected():
    out = run(HELP + """
server(1).setExpanded(True)
def slow(request):
    time.sleep(.5); return [port(p) for p in PORTS]
PORTS = ["ens1f0np0", "ens2f0np0", "ens3f0np0", "ens9f9"]
SERVERS[1].answers["/api/interfaces"] = slow
select(server(1).child(0), server(1).child(1))
during = []
QTimer.singleShot(150, lambda: during.append([names(1)[:3], w.refresh_interface_button.isEnabled(), note()]))
boxes = press(w.refresh_interface_button)
say(during=during, boxes=boxes, ports=names(1), picked=picked(), open=server(1).isExpanded(), note=note())
gives(1, *PORTS); pump(1)       # no slow answer is under way any more
gives(1, "ens1f0np0", "ens2f0np0")
press(w.refresh_interface_button); say(gone=[names(1), note()])
select(server(1).child(1)); press(w.remove_interface_button); select(server(1)); press(w.refresh_interface_button)
say(deleted=[names(1), note()])
""", UNTICKED)
    first = ["ens1f0np0", "ens2f0np0", "ens3f0np0"]
    assert out["during"] == [[first, False, "Asking TG 1 for the ports…"]]
    assert out["boxes"] == [] and out["open"]
    assert out["ports"] == first + ["ens9f9"]
    assert out["picked"] == ["TG 1 ens1f0np0", "TG 1 ens2f0np0"]
    assert out["note"].startswith("TG 1: 4 ports")
    assert out["gone"] == [["ens1f0np0", "ens2f0np0"],
                           "TG 1: 2 ports, gone: ens3f0np0, ens9f9"]
    assert out["deleted"] == [["ens1f0np0"], "TG 1: 1 port"]


def test_refresh_says_what_is_new_and_gone():
    from traffic_client.server_section import TrafficGenClientServerSection as Section
    said = Section._what_changed
    assert said("TG 0", ["a", "b"], ["a", "b"]) == "TG 0: 2 ports"
    assert said("TG 0", ["a", "b"], ["b"]) == "TG 0: 1 port, gone: a"
    assert said("TG 0", [], list("abcdefg")) == "TG 0: 7 ports, new: a, b, c, d, e, …"


def test_refresh_asks_all_selected_servers_or_the_ticked_ones():
    out = run(HELP + """
def both(): return [gives(n, "ens1f0np0", f"ens{x}") for n in (0, 1)]
x = 7; both(); select(server(0), server(1)); press(w.refresh_interface_button)
say(selected=[names(0), names(1), picked()])
x = 8; gives(0, "ens8"); gives(1, "ens8"); select()
tree.itemWidget(server(1), 2).setChecked(True); pump(.3)
n = len(SERVERS[0].asked); said = press(w.refresh_interface_button); say(ticked=[said, names(1)])
tree.itemWidget(server(1), 2).setChecked(False); pump(.3); say(none=press(w.refresh_interface_button))
""", UNTICKED)
    assert out["selected"] == [["ens1f0np0", "ens7"]] * 2 + [["TG 0", "TG 1"]]
    assert out["ticked"] == [[], ["ens8"]]
    (title, text, *_), = out["none"]
    assert title == "Refresh Interface List" and "Click one in the list" in text


def test_refresh_keeps_the_ports_when_the_server_gives_no_list():
    """They vanished without a word."""
    out = run(HELP + """
SERVERS[0].answers["/api/interfaces"] = (500, {"error": "ip is missing"})
gives(1, "ens1f0np0")
select(server(0), server(1)); boxes = press(w.refresh_interface_button)
say(boxes=boxes, ports=[names(0), names(1)], picked=picked(), url=SERVERS[0].url.split("//")[1])
""")
    (title, text, *_), = out["boxes"]
    assert title == "Refresh Interface List"
    assert f"TG 0 ({out['url']}): ip is missing" in text and "TG 1" not in text
    assert out["ports"] == [["ens1f0np0", "ens2f0np0", "ens3f0np0"], ["ens1f0np0"]]
    assert out["picked"] == ["TG 0", "TG 1"]


def test_delete_asks_when_the_port_has_streams():
    out = run(HELP + """
select(server(0).child(2)); say(without=[press(w.remove_interface_button), names(0)])
import traffic_client.server_section as section
ANSWERS = []
section.QMessageBox.question = staticmethod(lambda *a: (BOXES.append(("question",) + a[1:3]), ANSWERS.pop(0))[1])
ANSWERS[:] = [QMessageBox.No]
select(server(0).child(0), server(0).child(1), server(1).child(1))
say(no=[press(w.remove_interface_button), names(0), names(1)])
ANSWERS[:] = [QMessageBox.Yes]
say(yes=[len(press(w.remove_interface_button)), names(0), names(1)], removed=sorted(w.removed_interfaces), streams=sum(map(len, w.streams.values())))
""")
    assert out["without"] == [[], ["ens1f0np0", "ens2f0np0"]]
    ((title, text),), zero, one = out["no"]
    assert title == "Delete Port"
    assert "TG 0 - ens1f0np0: 2 streams" in text and "TG 1 - ens2f0np0: 1 stream\n" in text
    assert "TG 0 - ens2f0np0" not in text, "it has none"
    assert zero == ["ens1f0np0", "ens2f0np0"] and len(one) == 3
    assert out["yes"] == [1, [], ["ens1f0np0", "ens3f0np0"]]
    assert out["removed"] == ["TG 0 - ens1f0np0", "TG 0 - ens2f0np0", "TG 0 - ens3f0np0",
                              "TG 1 - ens2f0np0"]
    assert out["streams"] == 5


def test_delete_without_a_port_says_what_to_click():
    out = run(HELP + """
select(); none = press(w.remove_interface_button)
select(server(0)); say(boxes=[none, press(w.remove_interface_button)], ports=names(0))
""")
    for (title, text, *_), in out["boxes"]:
        assert title == "Delete Port" and "Click a port" in text and "Remove TGEN Chassis" in text
    assert len(out["ports"]) == 3


def test_add_brings_back_what_was_deleted():
    out = run(HELP + """
say(nothing=press(w.readd_port_button))
select(server(0).child(1), server(0).child(2), server(1).child(2)); press(w.remove_interface_button)
seen = {}
def parts(d):
    add, = [b for b in d.findChildren(QPushButton) if b.text() == "Add to the List"]
    return d.findChild(QTreeWidget), add
def look(d):
    t, add = parts(d)
    seen["rows"] = [[t.topLevelItem(i).text(0), t.topLevelItem(i).isExpanded(), [t.topLevelItem(i).child(j).text(0) for j in range(t.topLevelItem(i).childCount())]] for i in range(t.topLevelItemCount())]
    seen["add"] = [add.isEnabled()]
    t.topLevelItem(1).child(0).setCheckState(0, Qt.Checked); seen["add"].append(add.isEnabled())
    t.topLevelItem(1).child(0).setCheckState(0, Qt.Unchecked); seen["add"].append(add.isEnabled())
    t.topLevelItem(1).child(0).setCheckState(0, Qt.Checked); d.reject()
press(w.readd_port_button, look); say(seen=seen, cancelled=[names(0), names(1)])
def whole(d):
    t, add = parts(d); t.topLevelItem(0).setCheckState(0, Qt.Checked); add.click()
press(w.readd_port_button, whole); say(added=[names(0), names(1)], left=sorted(w.removed_interfaces))
""")
    (title, text, *_), = out["nothing"]
    assert title == "Add Ports" and "No port was deleted" in text
    assert out["seen"]["rows"] == [["TG 0", True, ["ens2f0np0", "ens3f0np0"]],
                                   ["TG 1", True, ["ens3f0np0"]]]
    assert out["seen"]["add"] == [False, True, False]
    assert out["cancelled"] == [["ens1f0np0"], ["ens1f0np0", "ens2f0np0"]]
    assert out["added"] == [["ens1f0np0", "ens2f0np0", "ens3f0np0"], ["ens1f0np0", "ens2f0np0"]]
    assert out["left"] == ["TG 1 - ens3f0np0"]
