"""A card that DPDK has stays in the server tree, marked, and streams can use
it as before. It was gone from the tree and from every list of ports."""
import pytest

pytest.importorskip("PyQt5")
from tests.ui_streams import HELPERS, run  # noqa: E402

BOUND = """
def cards_of(bound=True):
    rows = [port(p) for p in PORTS]
    if bound:
        rows[2].update(status="DPDK", dpdk=True, pci="0000:5e:00.0")
    return rows
SERVERS[1].answers["/api/interfaces"] = cards_of()
STREAMS["TG 1 - Port: ens3f0np0"] = STREAMS.pop("TG 1 - Port: ens2f0np0")
write_session()
"""
START = HELPERS + """
top = w.server_tree.topLevelItem(1)
wait(lambda: top.childCount() == 3 and top.child(2).text(1))
card, free = top.child(2), top.child(1)
"""


def client(code):
    return run(START + code, BOUND)


def test_the_card_is_marked_in_the_tree_until_it_is_given_back():
    out = client("""
say(names=[top.child(i).text(0) for i in range(3)], mark=card.text(1),
    tip=card.toolTip(0), others=[free.text(1), free.toolTip(0)])
SERVERS[1].answers["/api/interfaces"] = cards_of(False)
w.server_tree.itemWidget(top, 2).setChecked(True); pump(.3)
w.fetch_and_update_statistics()
say(back=wait(lambda: not card.text(1), 12), later=card.toolTip(0))
""")
    assert out["names"][2] == "ens3f0np0" and out["mark"] == "DPDK"
    assert "Used by DPDK" in out["tip"] and "unbind" in out["tip"]
    assert out["others"] == ["", "ens2f0np0 - Up"]
    assert out["back"] and out["later"] == "ens3f0np0 - Up"


def test_a_stream_starts_on_it_by_its_linux_name():
    out = client("""
w.server_tree.setCurrentItem(card)
T.selectRow(row("b3")); w.start_stream()
wait(lambda: sent("start"))
say(sent=sent("start"), card=[list(a[2]["streams"]) for a in SERVERS[1].asked
                              if a[1] == "/api/traffic/start"])
""")
    assert out["sent"] == [[1, ["b3"]]]
    assert "ens3f0np0" in out["card"][0][0]


def test_linux_can_not_turn_it_on_or_off():
    out = client("""
from PyQt5.QtWidgets import QMenu
menus = []
QMenu.exec_ = lambda menu, *_: menus.append(
    [[a.text(), a.isEnabled(), a.toolTip()] for a in menu.actions() if not a.isSeparator()])
for item in (free, card):
    w.server_tree.scrollToItem(item); pump(.1)
    w._on_server_tree_context_menu(w.server_tree.visualItemRect(item).center())
say(menus=menus)
""")
    linux, bound = out["menus"]
    assert [a[0] for a in linux][:2] == ["Online", "Offline"] and linux[2][0].startswith("MTU")
    assert [a[0] for a in linux][3:] == ["Reset Interface...", "Delete Port from List"]
    assert [a[1] for a in linux] == [True] * 5
    assert [a[1] for a in bound] == [False, False, False, True, True]
    assert "Unbind it first" in bound[0][2]


def test_the_lists_of_ports_name_it_too():
    out = client("""
from widgets.devices_tab import DevicesTab
from widgets.l2_emulation_tab import L2EmulationTab
found = w.findChild(DevicesTab)._known_ports().servers
say(ports=[[name, state] for tg, _name, ports in found if tg == "1"
           for name, state, _icon in ports],
    l2=[p["iface"] for p in w.findChild(L2EmulationTab)._known_ports(SERVERS[1].url, [])])
""")
    assert ["ens3f0np0", "DPDK"] in out["ports"]
    assert ["ens2f0np0", ""] in out["ports"]
    # The protocols of the L2 tab need Linux on the card.
    assert "ens2f0np0" in out["l2"] and "ens3f0np0" not in out["l2"]


def test_no_loss_is_counted_where_linux_counts_nothing():
    """Linux counts 0 packets on such a card: all of them looked lost."""
    out = client("""
from tests.test_ui_stats_ports import LOOK
exec(LOOK)
A, B, C = PORTS
sent_there = [5000]
def counted(_r):
    rows = cards_of(); rows[0]["tx"] = sent_there[0]
    rows[2].update(tx=0, rx=0)
    return rows
SERVERS[1].answers["/api/interfaces"] = counted
SERVERS[1].answers["/api/streams/stats"] = lambda _r: {"active_streams": [{
    "stream_id": "b1", "stream_name": "one", "interface": A, "rx_interface": C,
    "status": "Running", "tx_count": sent_there[0], "rx_count": sent_there[0],
    "tx_rate": 0.0, "rx_rate": 0.0, "frame_size": 100,
    "flow_tracking_enabled": True, "started_at": "2026-01-01T00:00:01"}]}
look(); sent_there[0] += 1000; look(); sent_there[0] += 1000; look()
say(lost=[cell(10, A), cell(10, C)], tip=tip(C), sent=cell(1, A))
""")
    assert out["lost"] == ["—", "—"]
    assert "DPDK has a port of the stream" in out["tip"]


# ---- what Linux would have to do on such a card ----

WHY = "DPDK has ens3f0np0. Send the stream with DPDK, or unbind the card."
REFUSES = f"""
def answer(r):
    # As the server does it: a stream without DPDK does not start there.
    rows = [(p.split(": ")[-1], s) for p, l in r.body["streams"].items() for s in l]
    said = {{"started_streams": [
        {{"stream_id": s["stream_id"], "stream_name": s["name"]}}
        for p, s in rows if p != "ens3f0np0"]}}
    no = [{{"stream_id": s["stream_id"], "stream_name": s["name"],
           "interface": p, "error": {WHY!r}}} for p, s in rows if p == "ens3f0np0"]
    return (409, dict(said, refused_streams=no)) if no else said
SERVERS[1].answers["/api/traffic/start"] = answer
"""
STATE = """
def state(sid):
    return [dot(sid), model(sid)["status"], sid in w._streams_in_flight()]
"""


def refusing(code):
    return run(START + STATE + code, BOUND + REFUSES)


def test_a_stream_without_dpdk_is_not_shown_as_running_there():
    """It was "running" without end and sent 0 packets."""
    out = refusing("""
w.server_tree.clearSelection(); before = state("b3")
T.selectRow(row("b3")); w.start_stream()
say(sent=sent("start"), before=before, after=state("b3"), boxes=BOXES)
""")
    assert out["sent"] == [[1, ["b3"]]]
    assert out["after"] == out["before"] and out["after"][1] == "stopped"
    (_kind, title, text), = out["boxes"]
    assert title == "Failed to Start Streams"
    assert text.endswith(f"three: {WHY}") and "HTTP" not in text


def test_start_all_starts_the_others_and_names_it():
    out = refusing("""
w.server_tree.clearSelection(); w.start_all_streams()
say(states={s: state(s)[1:] for s in ("a1", "b1", "b2", "b3")}, boxes=BOXES)
""")
    assert out["states"] == {"a1": ["running", False], "b1": ["running", False],
                             "b2": ["running", False], "b3": ["stopped", False]}
    (_kind, title, text), = out["boxes"]
    assert text.endswith(f"three: {WHY}") and "one" not in text


def test_a_change_that_is_refused_leaves_the_stream_as_it_runs():
    out = refusing("""
SERVERS[1].answers["/api/traffic/restart"] = (409, {"error": "no", "refused_streams": [
    {"stream_id": "b3", "stream_name": "three", "error": %r}]})
w.server_tree.clearSelection()
model("b3").update(status="running"); w.mark_stream_dirty("b3")
w.apply_stream()
say(status=model("b3")["status"], boxes=BOXES, dirty=list(w._dirty_stream_ids))
""" % WHY)
    assert out["status"] == "running" and out["dirty"] == ["b3"]
    text = out["boxes"][-1][2]
    assert "still running as before" in text and WHY in text


def test_a_stream_that_could_not_start_again_is_shown_as_stopped():
    """The server had ended it. It was shown as running."""
    out = refusing("""
SERVERS[1].answers["/api/traffic/restart"] = (409, {"error": "no", "refused_streams": [
    {"stream_id": "b1", "stream_name": "one", "error": %r, "ended": True}],
    "restarted_streams": [{"stream_id": "b2", "status": "started", "actual_engine": "scapy"}]})
w.server_tree.clearSelection()
for one in ("b2", "b1"): model(one).update(status="running"); w.mark_stream_dirty(one)
w.apply_stream()
say(status=[model(one)["status"] for one in ("b2", "b1")], boxes=BOXES, dirty=list(w._dirty_stream_ids))
""" % WHY)
    assert out["status"] == ["running", "stopped"] and out["dirty"] == []
    text = out["boxes"][-1][2]
    assert f"stopped, and could not start again. {WHY}" in text
    assert "as before" not in text


ADD = """
devices = w.findChild(__import__("widgets.devices_tab", fromlist=["x"]).DevicesTab)
w.server_tree.clearSelection(); w.server_tree.setCurrentItem(card); card.setSelected(True)
"""


def test_a_device_is_not_added_to_it():
    out = client(ADD + """
def user():
    box = app.activeModalWidget()
    try:
        box.device_name_input.setText("r1"); box.ok_button.click()
        say(port=box.iface_input.text(), refused=box.isVisible(), text=BOXES[-1][2])
        box.iface_input.setText("TG 1 - ens2f0np0"); box.ok_button.click()
        say(taken=not box.isVisible())
    finally:
        if box.isVisible(): box.reject()
QTimer.singleShot(60, user); devices.prompt_add_device()
say(ports=[p for p, found in w.all_devices.items() if found])
""")
    assert out["port"] == "TG 1 - ens3f0np0" and out["refused"]
    assert out["text"] == ("DPDK has ens3f0np0, and a device needs Linux on its port. "
                           "Choose another port, or unbind the card.")
    assert out["taken"] and out["ports"] == ["TG 1 - ens2f0np0"]


def test_a_device_is_not_pasted_to_it():
    out = client(ADD + """
w.copied_device = [{"Device Name": "r1", "MAC Address": "02:00:00:00:00:09"}]
devices.paste_device_to_interface()
say(boxes=BOXES[:], ports=[p for p, found in w.all_devices.items() if found])
free.setSelected(True); card.setSelected(False); devices.paste_device_to_interface()
say(later=[p for p, found in w.all_devices.items() if found])
""")
    (_kind, _title, text), = out["boxes"]
    assert text.startswith("DPDK has ens3f0np0") and out["ports"] == []
    assert out["later"] == ["TG 1 - ens2f0np0"]
