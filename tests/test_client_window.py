"""The whole client window: sizes, columns and what it keeps."""
import os

import pytest

pytest.importorskip("PyQt5")
from tests.client_window import ROOT, run_client  # noqa: E402


def test_the_window_fits_a_laptop_and_shows_whole_port_names():
    out = run_client("""
    w.resize(1280, 720); pump(.4)
    tree = w.server_tree
    top = tree.topLevelItem(0); top.setExpanded(True); pump(.2)
    name = tree.visualItemRect(top.child(1))
    need = tree.fontMetrics().horizontalAdvance(top.child(1).text(0))
    say(size=[w.width(), w.height()], least=w.minimumSizeHint().width(),
        name=top.child(1).text(0), seen=min(name.right(),
        tree.columnWidth(0), tree.viewport().width()) - name.left(), need=need,
        scrolled=tree.horizontalScrollBar().value())
    """)
    assert out["size"] == [1280, 720]
    assert out["least"] <= 1280
    assert out["name"] == "enp160s0f0np0"
    assert out["seen"] >= out["need"] and out["scrolled"] == 0


def test_the_width_of_the_port_tree_is_kept_for_the_next_start():
    out = run_client("""
    w.top_section.setSizes([420, 900]); pump(.1); want = w.top_section.sizes()
    w._save_window_layout()
    w.top_section.setSizes([200, 1200]); pump(.1)
    w._restore_window_layout(); pump(.1)
    say(want=want, got=w.top_section.sizes())
    """)
    assert out["want"] == out["got"]


def test_the_height_of_the_statistics_is_kept_for_the_next_start():
    out = run_client("""
    pump(.3)
    w.resizeDocks([w.statistics_dock], [300], Qt.Vertical); pump(.2)
    want = w.statistics_dock.height(); w._save_window_layout()
    again = TrafficGeneratorClient(server_url=SERVERS[0].url,
                                   server_explicitly_provided=True)
    again.show(); pump(.6)
    say(want=want, got=again.statistics_dock.height())
    """)
    assert abs(out["want"] - 300) < 20 and abs(out["got"] - out["want"]) < 20


def test_a_smaller_window_takes_from_both_halves():
    """The tabs alone gave the height: one row of a table was left at 1280x720."""
    out = run_client("""
    def look(): return [w.top_section.height(), w.statistics_dock.height()]
    w.resize(1440, 900); pump(.2); w.resizeDocks([w.statistics_dock], [440], Qt.Vertical); pump(.2)
    say(large=look()); w.resize(1280, 720); pump(.3); say(small=look())
    w.resize(1440, 900); pump(.3); say(again=look())
    w.resizeDocks([w.statistics_dock], [520], Qt.Vertical); pump(.2); mine = look()
    w.resize(1440, 880); pump(.3); say(mine=mine, kept=look())
    """)
    assert abs(out["large"][1] - 440) < 20
    assert abs(out["small"][1] - 360) < 20 and out["small"][0] > 230
    assert out["again"][0] > out["small"][0] and abs(out["again"][1] - out["small"][1]) < 20
    assert abs(out["mine"][1] - out["kept"][1]) < 5, "the user wants them that high"


def test_the_names_of_the_l2_columns_are_whole_in_a_narrow_window():
    out = run_client("""
    t = w.l2_emulation_tab; table = t._table; head = table.horizontalHeader()
    w.tab_widget.setCurrentWidget(t) if hasattr(w, "tab_widget") else None
    t.setParent(None); t.show()
    def cut():
        pump(.3)
        return [t.COLUMNS[c] for c in range(table.columnCount())
                if not table.isColumnHidden(c) and t.COLUMNS[c] and table.columnWidth(c) < head.sectionSizeHint(c)]
    t.resize(700, 400); say(narrow=cut())
    t.resize(1500, 400); say(wide=cut(), full=head.length() == table.viewport().width())
    """)
    assert out["narrow"] == out["wide"] == [] and out["full"]


def test_no_table_cuts_a_name_at_its_first_hyphen():
    """Wrapped, "tor-q5241-08" in a row of one line was shown as "tor-…"."""
    out = run_client("""
    d = w.devices_tab
    tables = {n: getattr(d, n) for n in ("devices_table", "bgp_table",
              "ospf_table", "isis_table", "dhcp_table", "vxlan_table")}
    tables.update(streams=w.stream_table, stats=w.statistics_table,
                  stream_stats=w.stream_statistics_table,
                  l2=w.l2_emulation_tab._table, tcp=w.stateful_tcp_tab._table)
    say(wrapped=[n for n, t in tables.items() if t.wordWrap()], n=len(tables))
    """)
    assert out["n"] == 11 and out["wrapped"] == []


PEERS = """
def peer(iface, name, port, text):
    return dict(id=f"{iface}|lldp|{name}", iface=iface, protocol="lldp",
                name=name, port=port, text=text, frames=5, age_s=3.0,
                lost=False, info={})
SERVERS[0].answers["/api/l2/peers"]["peers"] = [
    peer("eno8303", "mgmt-sw-a02.lab.example.net", "ge-0/0/41", "Mgmt 192.0.2.3"),
    peer("enp160s0f0np0", "tor-q5241-08.lab.example.net", "et-0/0/12:1", "Mgmt 192.0.2.9")]
"""


def test_the_l2_table_gives_its_room_to_the_names():
    out = run_client("""
    l2 = tab("L2 Emulation"); t = l2._table; l2.refresh()
    wait(lambda: t.rowCount() == 2); pump(.3)
    def cut():
        m = t.fontMetrics()
        return [t.item(r, c).text() for r in range(2)
                for c in (l2.COL_IFACE, l2.COL_VLAN, l2.COL_PEER, l2.COL_PEER_PORT)
                if m.horizontalAdvance(t.item(r, c).text()) + 6 > t.columnWidth(c)]
    wide = cut(), t.horizontalScrollBar().maximum()
    t.setColumnWidth(l2.COL_PEER, 90); pump(.1); l2.refresh(); pump(1)
    say(rows=t.rowCount(), wide=wide, mine=t.columnWidth(l2.COL_PEER))
    """, before=PEERS)
    assert out["rows"] == 2
    assert out["wide"] == [[], 0]
    assert out["mine"] == 90, "a width that the user chose was changed"


def test_a_session_with_several_servers_shows_the_ports_of_each():
    """Only the last server of the session was asked for its ports, once for
    each server; the others had none."""
    out = run_client("""
    pump(2.5)
    t = w.server_tree
    say(ports=[[t.topLevelItem(i).child(j).text(0)
                for j in range(t.topLevelItem(i).childCount())]
               for i in range(t.topLevelItemCount())],
        online=[s.get("online") for s in w.server_interfaces])
    """, before="""
    SERVERS += [Server(), Server()]
    for n, s in enumerate(SERVERS):
        s.answers["/api/interfaces"] = [port(f"eth{n}")]
    json.dump({"servers": [{"tg_id": n, "address": s.url, "interfaces": [],
                            "online": True} for n, s in enumerate(SERVERS)],
               "streams": {}, "devices": {}}, open(TMP + "/session.json", "w"))
    ARGS = {}
    """)
    assert out["ports"] == [["eth0"], ["eth1"], ["eth2"]]
    assert out["online"] == [True, True, True]


def test_two_servers_can_be_told_apart_in_a_narrow_list():
    """With the names of the ports in view both were "lab-r...:5050"."""
    out = run_client("""
    t = w.server_tree; item = t.topLevelItem(0); said = {}
    for name, address in (("usual", "http://lab-rack-07:5050"), ("other", "http://lab-rack-07:5051")):
        item.setText(1, address); index = t.indexFromItem(item, 1)
        for width in (300, 90):
            option = QStyleOptionViewItem(); option.initFrom(t); option.widget = t
            option.rect = QRect(0, 0, width, 28)
            t.itemDelegateForColumn(1).initStyleOption(option, index)
            said[name + str(width)] = option.text
    say(**said, kept=item.text(1))
    """)
    assert out["usual300"] == "lab-rack-07:5050" and out["usual90"] == "lab-rack-07"
    assert out["other300"] == out["other90"] == "lab-rack-07:5051"
    assert out["kept"] == "http://lab-rack-07:5051"


@pytest.mark.parametrize("from_the_menu", [False, True])
def test_a_server_that_answers_slowly_shows_its_ports(from_the_menu):
    """A busy server, or one behind a slow VPN, had no ports for minutes: each
    request for them was given up after two seconds."""
    out = run_client("""
    t = w.server_tree; slow = Server()
    def late(asked): time.sleep(3); return [port("eth7")]
    slow.answers["/api/interfaces"] = late
    def ports():
        return [t.topLevelItem(i).child(j).text(0) for i in range(t.topLevelItemCount())
                for j in range(t.topLevelItem(i).childCount())]
    server = {"tg_id": 1, "address": slow.url, "online": True}
    if FROM_THE_MENU: w.server_interfaces.append(server); w._fetch_interfaces_async(slow.url, server)
    else: w.server_interfaces.append(server); w.update_server_tree()
    end = time.monotonic() + 8
    while time.monotonic() < end and "eth7" not in ports(): pump(.1)
    say(ports=ports())
    """.replace("FROM_THE_MENU", str(from_the_menu)))
    assert "eth7" in out["ports"]


def test_an_error_in_a_click_does_not_end_the_client():
    """PyQt aborts the program for it, and the work was gone."""
    out = run_client("""
    told = []; w.statusBar().messageChanged.connect(told.append)
    def broken(): raise RuntimeError("made up")
    b = QPushButton("x"); b.clicked.connect(broken)
    for _ in range(12): b.click()
    timer = QTimer(); timer.timeout.connect(broken); timer.start(10)
    pump(.3); timer.stop()
    log = open(uncaught.log_path()).read()
    say(alive=w.isVisible(), told=[t for t in told if 'goes on' in t],
        path=uncaught.log_path(), times=log.count("RuntimeError: made up"))
    """)
    assert out["alive"]
    assert out["told"] and out["path"] in out["told"][0]
    assert 1 < out["times"] <= 4, "each tick of the timer was written down"


def test_the_client_starts_with_this_safety_net():
    with open(os.path.join(ROOT, "run_tgen_client.py")) as f:
        assert "uncaught.install()" in f.read()


def test_the_statistics_leave_half_of_a_small_window():
    """On a 1280x720 screen the tabs above had a strip of about 100 px."""
    out = run_client("""
    before = -1             # it slides to its height
    while w.statistics_dock.height() != before:
        before = w.statistics_dock.height(); pump(.7)
    say(dock=before, window=w.height())
    """, before="""
    _show = TrafficGeneratorClient.show
    def show(self): self.resize(1280, 720); _show(self)
    TrafficGeneratorClient.show = show
    """)
    assert out["window"] == 720
    assert out["dock"] <= 362
