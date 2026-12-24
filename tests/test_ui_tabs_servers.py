"""Topology, L2 Emulation and Stateful TCP show one server: which one that is,
and what they say when there is none or when it does not answer."""
import pytest

pytest.importorskip("PyQt5")
from tests.test_ui_tabs_tcp import SESSIONS  # noqa: E402
from tests.test_ui_tabs_topology import TWO, run  # noqa: E402

TABS = ["Topology", "L2 Emulation", "Stateful TCP"]

SESSION_FILE = """
def session_file(*servers):
    json.dump({"servers": [{"tg_id": n, "address": s.url, "interfaces": [],
                            "online": True} for n, s in enumerate(servers)],
               "streams": {}, "devices": {}}, open(TMP + "/session.json", "w"))
ARGS = {}
SERVERS[0].answers["/api/l2/sessions"] = {"sessions": [
    {"session_id": "s1", "protocol": "lldp", "iface": "ens1f0np0",
     "running": True, "config": {}, "counters": {"frames_sent": 5}}]}
"""


def test_a_ticked_server_is_followed_like_a_clicked_one():
    out = run("""
    choose(0); t = tab("Topology"); wait(lambda: len(t._cards) == 3)
    def box(n):
        return w.server_tree.itemWidget(w.server_tree.topLevelItem(n), 2)
    box(1).click(); wait(lambda: "d21" in t._cards, 3); pump(.2)
    one = sorted(t._cards), t._info_label.text()
    box(1).click(); wait(lambda: "d1" in t._cards, 3); pump(.2)
    say(one=one, zero=[sorted(t._cards), t._info_label.text()])
    """, TWO)
    assert out["one"][0] == ["d21", "d22"]
    assert out["one"][1].startswith("TG 1 ")
    assert out["zero"][0] == ["d1", "d2", "d3"]
    assert out["zero"][1].startswith("TG 0 ")


def test_the_only_server_needs_no_choice():
    out = run("""
    say(chosen=[w.server_url, len(w.server_tree.selectedItems())])
    t = tab("Topology"); wait(lambda: t._cards, 3); pump(.2)
    say(cards=sorted(t._cards), line=t._info_label.text())
    for name in "L2 Emulation", "Stateful TCP":
        t = tab(name); wait(lambda: t._table.rowCount(), 3)
        say(**{name: t._table.rowCount()})
    """, SESSIONS, SESSION_FILE, "session_file(SERVERS[0])\n")
    assert out["chosen"] == [None, 0]
    assert out["cards"] == ["d1", "d2", "d3"]
    assert out["line"].startswith("TG 0 ")
    assert out["L2 Emulation"] == 1 and out["Stateful TCP"] == 3


def test_with_several_servers_the_tabs_say_to_choose_one():
    out = run("""
    def words(t):
        inside = t._view if hasattr(t, "_view") else t._table
        rows_ = len(t._cards) if hasattr(t, "_cards") else t._table.rowCount()
        return [t._info_label.text(), " ".join(
            l.text() for l in inside.findChildren(QLabel) if l.isVisible()),
                rows_]
    box = w.server_tree.itemWidget(w.server_tree.topLevelItem(0), 2)
    for name in %r:
        t = tab(name); pump(.3); none = words(t)
        box.click(); wait(lambda: words(t)[2], 3); pump(.2); some = words(t)
        box.click(); pump(.3)
        say(**{name: [none, some, words(t)]})
    say(asked=[p for _m, p, _b in SERVERS[1].asked if "sessions" in p
               or p == PATH])
    """ % TABS, SESSIONS, SESSION_FILE, """
    SERVERS.append(Server()); session_file(*SERVERS)
    """)
    for name in TABS:
        none, some, again = out[name]
        assert none == ["Choose a server on the left."] * 2 + [0], name
        assert some[1] == "" and some[2], name
        assert "Choose" not in some[0], name
        # Its rows do not stay when the tick is taken away.
        assert again == none, name
    assert out["asked"] == []


def test_without_a_server_the_tabs_say_how_to_add_one():
    out = run("""
    for name in %r:
        t = tab(name); pump(.3); say(**{name: t._info_label.text()})
    """ % TABS, SESSION_FILE, "session_file()\n_WAIT = wait\n"
              "wait = lambda cond, seconds=8: _WAIT(cond, .3)\n")
    for name in TABS:
        assert "Server → Add TGEN Chassis" in out[name], name
