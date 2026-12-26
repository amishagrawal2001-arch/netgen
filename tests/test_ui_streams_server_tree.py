"""What the server tree offers for a port or a server reaches that one."""
import pytest

pytest.importorskip("PyQt5")
from tests.ui_streams import UNTICKED, run  # noqa: E402

RESET = """
def slow(request):
    time.sleep(1); return {"success": True, "message": "cleared"}
for s in SERVERS:
    s.answers["/api/interface/reset"] = slow
"""


def test_reset_goes_to_the_server_of_each_port_and_the_window_stays_usable():
    out = run("""
pick((0, 1), (1, 2))
ticks, during = [], []
t = QTimer(); t.timeout.connect(lambda: (ticks.append(1), during.append(
    w.reset_interface_button.isEnabled()))); t.start(50)
QTimer.singleShot(300, w.update_server_tree)     # the tree is built again
w.reset_interface_button.click(); t.stop()
say(asked=[[b["interface"] for m, p, b in s.asked if p == "/api/interface/reset"]
           for s in SERVERS], ticks=len(ticks), during=any(during),
    after=w.reset_interface_button.isEnabled(), boxes=BOXES)
""", RESET)
    assert out["asked"] == [["ens2f0np0"], ["ens3f0np0"]]
    assert out["ticks"] > 20 and not out["during"] and out["after"]
    question, answer = out["boxes"]
    for name in ("TG 0 - ens2f0np0", "TG 1 - ens3f0np0"):
        assert name in question[2]
        assert f"{name}: cleared" in answer[2]


def test_a_reset_that_fails_on_one_server_names_it():
    out = run("""
SERVERS[1].answers["/api/interface/reset"] = (500, {"error": "no such port"})
pick((0, 1), (1, 1)); w.reset_selected_interface()
say(boxes=BOXES)
""", RESET)
    text = out["boxes"][-1][2]
    assert "TG 0 - ens2f0np0: cleared" in text
    assert "TG 1 - ens2f0np0: no such port" in text


def test_the_tick_box_of_a_server_is_right_after_another_is_removed():
    out = run("""
t = w.server_tree
t.clearSelection(); t.setCurrentItem(t.topLevelItem(0)); pump(.3)
w.remove_selected_server(); pump(.3)
def tick(i, on):
    t.itemWidget(t.topLevelItem(i), 2).setChecked(on); pump(.1)
    return [s["tg_id"] for s in w.selected_servers]
say(rows=[t.topLevelItem(i).text(1) for i in range(t.topLevelItemCount())],
    first=tick(0, True), url=w.server_url, none=tick(0, False),
    second=tick(1, True), urls=[s.url for s in SERVERS])
""", UNTICKED + """
SERVERS.append(Server()); SERVERS[2].answers = dict(SERVERS[1].answers)
write_session()
""")
    assert out["rows"] == out["urls"][1:]
    assert out["first"] == [1] and out["url"] == out["urls"][1]
    assert out["none"] == [] and out["second"] == [2]


def test_set_online_paints_the_port_of_that_server():
    out = run("""
w._update_iface_icon_for_operstate(SERVERS[1].url, "ens1f0np0", "down")
say(states=[ports(n)["ens1f0np0"] for n in (0, 1)])
""")
    assert out["states"] == ["Up", "Down"]


def test_the_server_list_shows_whole_names_the_address_and_the_tick_boxes():
    """The address was "http..." and the tick boxes were cut off."""
    out = run("""
from PyQt5.QtWidgets import QStyleOptionViewItem
t = w.server_tree
def view():
    item = t.topLevelItem(0)
    option = QStyleOptionViewItem()
    t.itemDelegateForColumn(1).initStyleOption(option, t.indexFromItem(item, 1))
    need = [t.header().sectionSizeHint(0), 0, t.header().sectionSizeHint(2)]
    return dict(scrolls=t.horizontalScrollBar().maximum(), shown=option.text,
                keeps=item.text(1), url=SERVERS[0].url,
                whole=[t.columnWidth(c) >= need[c] for c in (0, 2)],
                address=t.columnWidth(1) >= 60)
t.collapseAll(); pump(.5); say(closed=view())
t.topLevelItem(0).setExpanded(True); pump(.6); say(open=view())
w.update_server_tree(); pump(.3); say(again=view())
""")
    for when in ("closed", "open", "again"):
        seen = out[when]
        assert seen["scrolls"] == 0 and all(seen["whole"]) and seen["address"]
        assert seen["keeps"] == seen["url"]
        assert seen["shown"] == seen["url"].split("//")[1]


def test_several_selected_ports_stay_selected_when_the_tree_is_drawn_again():
    """Only the one that was clicked last came back."""
    out = run("""
t = w.server_tree
def chosen():
    return sorted([i.parent().text(1) == SERVERS[1].url, i.text(0)] for i in t.selectedItems())
t.clearSelection(); t.setCurrentItem(t.topLevelItem(1).child(2))
pick((0, 0), (1, 0), (1, 1)); before = chosen()
w.update_server_tree(); pump(.3); say(before=before, after=chosen())
""")
    assert out["before"] == out["after"] == [
        [False, "ens1f0np0"], [True, "ens1f0np0"], [True, "ens2f0np0"]]
