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


def test_a_lost_server_can_be_read_on_a_laptop(monkeypatch):
    """At 1280 px the line had room for "The server …" only, and the count
    stayed green."""
    monkeypatch.setenv("QT_FONT_DPI", "72")     # as large as on a real Mac
    out = run("""
    w.resize(1280, 720); pump(.3)
    def now(t):
        chip = QTextDocument(); chip.setHtml(t._count_chip.text())
        return dict(drawn=QLabel.text(t._info_label), full=t._info_label.text(),
                    tip=t._info_label.toolTip(), chip=chip.toPlainText(),
                    rows=t._table.rowCount(), width=w.width(),
                    filter=t._filter_edit.width())
    tabs = {n: tab(n) for n in ("Stateful TCP", "L2 Emulation")}
    for n, t in tabs.items():
        tab(n); wait(lambda: t._table.rowCount(), 3); pump(.2)
        say(**{n + " well": now(t)})
    SERVERS[0].http.shutdown(); SERVERS[0].http.server_close()
    for n, t in tabs.items():
        tab(n); t.refresh(); wait(lambda: t._info_label.text(), 5); pump(.2)
        say(**{n + " lost": now(t)})
    t._on_refresh_ok({"sessions": []}, 200); say(back=now(t))
    """, SESSIONS, """
    _f = app.font(); _f.setPointSize(13); app.setFont(_f)
    SERVERS[0].answers["/api/l2/sessions"] = {"sessions": [
        {"session_id": f"s{n}", "protocol": "lacp", "iface": f"ens{n}f0np0",
         "running": True, "config": {}, "counters": {}} for n in range(3)]}
    SERVERS[0].answers["/api/l2/peers"]["peers"] = [
        {"id": f"p{n}", "protocol": "lacp", "iface": f"ens{n}f0np0",
         "name": f"sw{n}", "text": "Up", "lost": False} for n in range(12)]
    """)
    for name in "Stateful TCP", "L2 Emulation":
        well, lost = out[name + " well"], out[name + " lost"]
        assert "3 running" in well["chip"] and well["drawn"] == "", name
        assert lost["rows"] == well["rows"] and lost["chip"] == "no answer"
        assert lost["drawn"] == lost["full"] == "The server does not answer."
        text, why = lost["tip"].split("\n", 1)
        assert text == lost["full"] and "Error" in why
        assert lost["filter"] >= 120 and lost["width"] == 1280, name
    assert "0 running" in out["back"]["chip"]


def test_a_server_that_is_too_old_says_so_again_after_a_pause():
    out = run("""
    t = tab("Stateful TCP"); wait(lambda: t._unsupported, 3); pump(.2)
    seen = [t._count_chip.text()]
    t._on_refresh_failed("ConnectTimeout: ", 0)
    seen.append(t._count_chip.text())
    t._on_refresh_failed("HTTP 404", 404)
    say(seen=seen + [t._count_chip.text()], line=t._info_label.text())
    """)
    assert out["seen"] == ["unavailable", "no answer", "unavailable"]
    assert "upgrade" in out["line"]
