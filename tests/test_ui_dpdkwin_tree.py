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
    [[a.text(), a.isEnabled(), a.toolTip()] for a in menu.actions()])
for item in (free, card):
    w.server_tree.scrollToItem(item); pump(.1)
    w._on_server_tree_context_menu(w.server_tree.visualItemRect(item).center())
say(menus=menus)
""")
    linux, bound = out["menus"]
    assert [a[1] for a in linux] == [True, True]
    assert [a[1] for a in bound] == [False, False]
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
