"""The L2 Emulation tab: a partner that went away can be seen, a refused start
keeps the entries, and the table can be copied and searched."""
import pytest

pytest.importorskip("PyQt5")
import widgets.l2_emulation_tab as T  # noqa: E402
from tests.client_window import run_client  # noqa: E402
from tests.test_l2_ports_and_peers_ui import (  # noqa: E402,F401
    answer, app, heard, said, sent, session, tab, text)


def partner():
    return heard(state="Up", discriminator=1, your_discriminator=7, diag="")


def bfd(**config):
    return session("a", "bfd", dst_ip="10.0.0.2", my_discriminator=7, **config)


def color(tab, row, col):
    return tab._table.item(row, col).foreground().color().name()


def test_a_partner_that_went_away_is_red_then_gone(tab):
    s = [bfd()]
    tab._on_refresh_ok(answer(s, [partner()]), 200)
    assert "<b>1</b>" in tab._count_chip.text()
    assert "1 peer" in tab._count_chip.text()

    got = answer(s, [dict(partner(), lost=True, age_s=97.0)])
    tab._on_refresh_ok(got, 200)
    assert text(tab, 0, tab.COL_PEER_STATE).endswith("1m 37s ago")
    assert color(tab, 0, tab.COL_PEER_STATE) == "#dc2626"
    assert "1 peer" not in tab._count_chip.text()

    # After two minutes the server does not know it any more.
    tab._last_peer["a"] = (tab._last_peer["a"][0], T.time.monotonic() - 300)
    tab._on_refresh_ok(answer(s), 200)
    assert text(tab, 0, tab.COL_PEER_STATE) == "Gone, heard 5m 0s ago"
    assert color(tab, 0, tab.COL_PEER_STATE) == "#b45309"
    assert "10.0.0.2" in tab._table.item(0, tab.COL_PEER_STATE).toolTip()

    # One that never had a partner says so, as before.
    tab._on_refresh_ok(answer(s + [session("b", "pim", iface="eth2")]), 200)
    assert text(tab, 1, tab.COL_PEER_STATE) == "No PIM device heard yet"
    # Another server's sessions have nothing to do with it.
    tab._show_server("http://other:5050")
    assert tab._last_peer == {}


def test_old_peers_do_not_stay_when_the_question_keeps_failing(tab):
    s = [bfd()]
    tab._on_refresh_ok(answer(s, [partner()]), 200)
    for want in (True, True, False):
        tab._on_refresh_ok({"sessions": s, "peers": None}, 200)
        assert (text(tab, 0, tab.COL_PEER) == "10.0.0.2") is want
    assert "not known" in tab._info_label.text()
    tab._on_refresh_ok(answer(s, [partner()]), 200)
    assert text(tab, 0, tab.COL_PEER) == "10.0.0.2"
    assert tab._info_label.text() == ""


def test_long_times_and_large_numbers_fit(tab):
    assert [tab._fmt_uptime(n) for n in (47, 309, 183420)] == [
        "47s", "5m 9s", "50h 57m"]
    s = session("a")
    s["counters"].update(frames_sent=123456789, uptime_s=183420)
    tab._on_refresh_ok(answer([s]), 200)
    item = tab._table.item(0, tab.COL_FRAMES)
    need = tab._table.fontMetrics().horizontalAdvance("999,999")
    assert tab._table.columnWidth(tab.COL_FRAMES) >= need + 6
    # What does not fit is shown on hover.
    assert item.text() in item.toolTip()


def test_the_filter_finds_what_the_row_shows(tab):
    tab._on_refresh_ok(answer(
        [bfd(vlan_id=207), session("b", "pim", iface="eth2")],
        [dict(partner(), vlan=207)]), 200)

    def left(words):
        tab._filter_edit.setText(words)
        return [r["sid"] for n, r in enumerate(tab._rows)
                if not tab._table.isRowHidden(n)]
    assert left("207") == ["a"]
    assert left("10.0.0.2") == ["a"]
    assert left("00:00:00:BB") == ["a"]
    assert left("no pim device") == ["b"]
    assert left("nothing like it") == []
    label = tab._empty._label
    assert label.text() == "No row matches the filter."
    assert not label.isHidden()
    assert left("") == ["a", "b"] and label.isHidden()


def test_rows_can_be_copied():
    out = run_client("""
    t = tab("L2 Emulation"); wait(lambda: t._table.rowCount() == 3)
    clip = app.clipboard(); clip.setText("before")
    t._table.setFocus(); t._table.selectRow(1)
    QTest.keyClick(t._table, Qt.Key_C, Qt.ControlModifier); pump(.1)
    one = clip.text()
    t._filter_edit.setText("ens1f0np2"); t._copy_rows(every=True)
    many = clip.text()
    # In a text box the keys mean the text.
    t._filter_edit.setFocus(); t._filter_edit.selectAll()
    QTest.keyClick(t._filter_edit, Qt.Key_C, Qt.ControlModifier); pump(.1)
    say(one=one, many=many, box=clip.text(), boxes=BOXES)
    """, before="""
    SERVERS[0].answers["/api/l2/sessions"] = {"sessions": [
        {"session_id": f"s{n}", "protocol": "lldp", "iface": f"ens1f0np{n}",
         "running": True, "config": {}, "counters": {"frames_sent": n}}
        for n in range(3)]}
    """)
    lines = [line.split("\t") for line in out["one"].splitlines()]
    assert len(lines) == 2 and len(lines[0]) == len(lines[1])
    assert "Interface" in lines[0] and "ens1f0np1" in lines[1]
    many = out["many"].splitlines()
    assert len(many) == 2 and "ens1f0np2" in many[1]
    assert out["box"] == "ens1f0np2" and out["boxes"] == []


def test_after_a_refusal_the_entries_are_still_there():
    out = run_client("""
    t = tab("L2 Emulation"); pump(.6); again = []
    def modal(then):
        def look():
            dlg = app.activeModalWidget()
            QTimer.singleShot(30, look) if dlg is None else then(dlg)
        QTimer.singleShot(30, look)
    def fill(dlg):
        dlg._lldp_system_name.setText("typed-by-hand"); dlg._ok_btn.click()
    def look(dlg):
        again.append([dlg._lldp_system_name.text(), dlg.chosen_ports()]); dlg.reject()
    modal(fill); t._on_start_clicked(["ens1f0np0"], "lldp"); modal(look)
    wait(lambda: again)
    say(again=again, boxes=BOXES, open=app.activeModalWidget() is not None,
        n=sum(p == "/api/l2/lldp/start" for _m, p, _b in SERVERS[0].asked))
    """, before="""
    SERVERS[0].answers["/api/l2/lldp/start"] = (400, {"error": "bad name"})
    """)
    assert out["again"] == [["typed-by-hand", ["ens1f0np0"]]]
    assert out["boxes"][0][0] == "question" and "bad name" in out["boxes"][0][2]
    assert out["n"] == 1 and not out["open"]


def test_a_silent_vrrp_router_is_a_backup(tab):
    """It was red, "Lost", then "Gone": but a backup router never talks."""
    ours = [session("v", "vrrp", vrid=10, version=3)]
    router = dict(partner(), protocol="vrrp", text="VRID 10 master, priority 100",
                  info={"vrid": 10, "priority": 100, "version": 3})
    tab._on_refresh_ok(answer(ours, [router]), 200)
    got = answer(ours, [dict(router, lost=True, text="Lost", age_s=12.0)])
    tab._on_refresh_ok(got, 200)
    want = "Silent for 12s, this session is master"
    assert text(tab, 0, tab.COL_PEER_STATE) == want
    assert color(tab, 0, tab.COL_PEER_STATE) == "#166534"
    tab._last_peer["v"] = (tab._last_peer["v"][0], T.time.monotonic() - 300)
    tab._on_refresh_ok(answer(ours), 200)
    assert text(tab, 0, tab.COL_PEER_STATE) == want.replace("12s", "5m 0s")
    assert "A backup router is silent" in tab._table.item(0, tab.COL_PEER_STATE).toolTip()


@pytest.mark.parametrize("ours, first", [("192.0.2.14", "192.0.2.1"), ("2001:db8::14", "fe80::1")])
def test_the_peer_is_named_by_an_address_of_our_kind(tab, ours, first):
    """One switch, and the row of an IPv4 session named it "fe80::1  +1"."""
    both = [dict(partner(), protocol="pim", id=a, name=a, address=a, text="Hello", info={})
            for a in ("fe80::1", "192.0.2.1")]
    tab._on_refresh_ok(answer([session("p", "pim", src_ip=ours)], both), 200)
    assert text(tab, 0, tab.COL_PEER) == f"{first}  +1"
