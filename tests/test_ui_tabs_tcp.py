"""The Stateful TCP tab in the whole window: the rows stay where they are,
Stop goes to the server that is shown, and errors can be seen."""
import textwrap

import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402

SESSIONS = """
from widgets.stateful_tcp_tab import _StatefulTcpConfigDialog as Dialog
API = "/api/stateful_tcp/"
def tcp(sid, running=True, port=5001, **counters):
    return {"session_id": sid, "role": "client", "protocol": "raw",
            "running": running, "config": {"dst_ip": "10.0.0.2", "dst_port": port},
            "counters": dict({"conns_established": 5, "conns_failed": 0,
                              "bytes_tx": 10, "bytes_rx": 10, "uptime_s": 60,
                              "last_error": None}, **counters)}
def serve(server, *sessions):
    server.answers[API + "sessions"] = {"sessions": list(sessions)}
    server.answers[API + "stop"] = lambda h: {"stopped": True}
def sent(server, what):
    return [b for _m, p, b in server.asked if p == API + what]
def ids(t):
    return [t._table.item(r, 0).data(Qt.UserRole)
            for r in range(t._table.rowCount())]
def chosen(t):
    return [ids(t)[i.row()] for i in t._table.selectionModel().selectedRows()]
def shown(t, *want):
    return wait(lambda: ids(t) == list(want))
def stop_button(t, sid):
    return t._table.cellWidget(ids(t).index(sid), t.COL_ACTION)
def modal(then):
    '''Call `then` with the next window that waits for an answer.'''
    def look():
        dlg = app.activeModalWidget()
        QTimer.singleShot(30, look) if dlg is None else then(dlg)
    QTimer.singleShot(30, look)
def choose(n):
    w.server_tree.setCurrentItem(w.server_tree.topLevelItem(n))
def button(dlg, text):
    return next(b for b in dlg.findChildren(QPushButton) if b.text() == text)
serve(SERVERS[0], tcp("aaaa"), tcp("bbbb"), tcp("cccc"))
"""

TWO = """
SERVERS.append(Server())
serve(SERVERS[1], tcp("other"))
import socket
_s = socket.socket(); _s.bind(("127.0.0.1", 0))
json.dump({"servers": [{"tg_id": n, "address": a, "interfaces": [],
                        "online": True} for n, a in enumerate(
                            [s.url for s in SERVERS]
                            + [f"http://127.0.0.1:{_s.getsockname()[1]}"])],
           "streams": {}, "devices": {}}, open(TMP + "/session.json", "w"))
ARGS = {}
"""


def run(code, *more):
    return run_client(code, before=SESSIONS + "".join(map(textwrap.dedent, more)))


def test_the_selection_stays_with_its_session():
    out = run("""
    t = tab("Stateful TCP"); shown(t, "aaaa", "bbbb", "cccc")
    t._table.selectRow(1); before = chosen(t)
    serve(SERVERS[0], tcp("aaaa"), tcp("bbbb", False), tcp("cccc"), tcp("dddd"))
    t.refresh(); wait(lambda: t._table.rowCount() == 4); pump(.2)
    say(before=before, order=ids(t), after=chosen(t))
    head = t._table.horizontalHeader(); t._table.setSortingEnabled(True)
    t._table.sortByColumn(t.COL_SID, Qt.DescendingOrder)
    t.refresh(); pump(.5)
    say(sorted=ids(t), then=chosen(t))
    stop_button(t, "cccc").click(); wait(lambda: sent(SERVERS[0], "stop"))
    say(stopped=sent(SERVERS[0], "stop"))
    """)
    assert out["before"] == out["after"] == out["then"] == ["bbbb"]
    # In the server's order until the user sorts; ended ones not on top.
    assert out["order"] == ["aaaa", "bbbb", "cccc", "dddd"]
    assert out["sorted"] == ["dddd", "cccc", "bbbb", "aaaa"]
    assert out["stopped"] == [{"session_id": "cccc"}]


def test_stop_goes_to_the_server_whose_rows_are_shown():
    out = run("""
    choose(0); t = tab("Stateful TCP"); shown(t, "aaaa", "bbbb", "cccc")
    choose(1); pump(.3); before = ids(t)            # its answer is on the way
    stop_button(t, "bbbb").click()
    t._on_stop_all()
    t._table.selectRow(0); modal(lambda dlg: dlg.close()); t._on_stop_selected()
    pump(.3)
    say(before=before, zero=sent(SERVERS[0], "stop"), one=sent(SERVERS[1], "stop"))
    shown(t, "other"); t._on_stop_all(); wait(lambda: sent(SERVERS[1], "stop"))
    say(zero_then=len(sent(SERVERS[0], "stop")), one_then=sent(SERVERS[1], "stop"))
    say(asked=[b[2] for b in BOXES if b[0] == "question"])
    choose(2); wait(lambda: not ids(t), 5)
    say(dead=[ids(t), t._info_label.text(), t._empty_overlay._label.text()])
    """, TWO, """
    def slow(_h):
        time.sleep(1.5); return {"sessions": [tcp("other")]}
    SERVERS[1].answers[API + "sessions"] = slow
    """)
    assert out["before"] == ["aaaa", "bbbb", "cccc"]
    assert sorted(out["zero"], key=str) == sorted(
        [{"session_id": "bbbb"}, {}, {"session_id": "aaaa"}], key=str)
    assert out["one"] == []
    assert out["zero_then"] == 3 and out["one_then"] == [{}]
    assert "TG 0 " in out["asked"][0] and "TG 1 " in out["asked"][1]
    assert out["dead"] == [[], "The server does not answer.",
                           "It is not known what runs on this server: it does "
                           "not answer."]


def test_a_late_answer_of_another_server_is_not_shown():
    out = run("""
    choose(0); t = tab("Stateful TCP"); shown(t, "aaaa", "bbbb", "cccc")
    SERVERS[0].answers[API + "sessions"] = slow; choose(1)
    wait(lambda: sent(SERVERS[1], "sessions"), 5); choose(0)     # asked, and its answer is on the way
    seen = set()
    for _ in range(40):
        pump(.05); seen.update(ids(t))
    say(asked=len(sent(SERVERS[1], "sessions")), seen=sorted(seen))
    """, TWO, """
    late = {s.url[7:]: s.answers[API + "sessions"] for s in SERVERS}
    def slow(h):
        time.sleep(.6); return late[h.headers["Host"]]
    SERVERS[1].answers[API + "sessions"] = slow
    """)
    assert out["asked"] and out["seen"] == ["aaaa", "bbbb", "cccc"]


def test_a_stop_that_did_nothing_is_told():
    out = run("""
    t = tab("Stateful TCP"); shown(t, "aaaa", "bbbb", "cccc")
    SERVERS[0].answers[API + "stop"] = {"stopped": False}
    stop_button(t, "aaaa").click(); wait(lambda: BOXES)
    SERVERS[0].answers[API + "stop"] = (403, {"error": "no"})
    stop_button(t, "aaaa").click(); wait(lambda: len(BOXES) == 2)
    seen = []
    def read(dlg):
        seen.extend(l.text() for l in dlg.findChildren(QLabel)); dlg.close()
    SERVERS[0].answers[API + "stop"] = {"stopped": False}
    t._table.selectRow(1); modal(read); t._on_stop_selected(); wait(lambda: seen)
    say(boxes=BOXES, bulk=" ".join(seen))
    """)
    (kind, title, text), refused = out["boxes"]
    assert (kind, title) == ("warning", "Stop failed")
    assert "no such session" in text
    assert "operator" in refused[2] and "403" in refused[2]
    assert "Stopped 0 of 1" in out["bulk"]


def test_a_session_that_only_fails_does_not_look_well():
    out = run("""
    t = tab("Stateful TCP"); shown(t, "aaaa", "bbbb", "cccc")
    hidden = t._table.isColumnHidden(t.COL_ERR)
    bad = dict(conns_established=0, conns_failed=9,
               last_error="ConnectionRefusedError: [Errno 111] Connection refused")
    serve(SERVERS[0], tcp("aaaa", **bad), tcp("bbbb", False, **bad), tcp("cccc"),
          tcp("dddd", conns_failed=1, last_error="TimeoutError: "),
          tcp("eeee", conns_established=0))
    t.refresh(); wait(lambda: t._table.rowCount() == 5); pump(.2)
    bar = t._table.horizontalScrollBar().maximum()
    say(hidden=hidden, shown=not t._table.isColumnHidden(t.COL_ERR), bar=bar,
        rows=[[r[t.COL_STATUS], r[t.COL_ERR]] for r in rows(t._table)],
        tip=t._table.item(0, t.COL_ERR).toolTip())
    serve(SERVERS[0], tcp("cccc")); t.refresh(); shown(t, "cccc"); pump(.1)
    say(again=t._table.isColumnHidden(t.COL_ERR))
    """)
    assert out["hidden"] and out["shown"] and out["again"]
    assert out["rows"] == [
        ["● Failing", "Connection refused"], ["● Failed", "Connection refused"],
        ["● Running", ""], ["● Running", "TimeoutError: "], ["● Running", ""]]
    assert out["tip"].startswith("ConnectionRefusedError: [Errno 111]")


def test_a_client_whose_tls_handshakes_all_fail_does_not_look_well():
    """The server counts a connection before the handshake."""
    out = run("""
    t = tab("Stateful TCP"); shown(t, "aaaa", "bbbb", "cccc")
    def tls(sid, running=True, tls=True, role="client", at_once=1, **counters):
        s = tcp(sid, running, **dict(bytes_tx=0, bytes_rx=0,
                                     last_error="SSLError: no", **counters))
        s["role"] = role; s["config"].update(tls=tls, concurrency=at_once)
        return s
    def conns(attempted, established, failed):
        return dict(conns_attempted=attempted, conns_established=established,
                    conns_failed=failed)
    serve(SERVERS[0],
        tls("all fail", **conns(900, 900, 899)),
        tls("ended", False, **conns(900, 900, 900)),
        tls("eight at once", at_once=8, **conns(900, 895, 892)),
        # These did something.
        tls("most went well", **conns(900, 900, 40)),
        tls("then the server went", **conns(900, 100, 800)),
        tls("nothing failed", **conns(3, 3, 0)),
        tls("no TLS", tls=False, **conns(900, 900, 900)),
        tls("listens", role="server", **conns(900, 900, 900)))
    t.refresh(); wait(lambda: t._table.rowCount() == 8); pump(.2)
    say(rows={s: r[t.COL_STATUS] for s, r in zip(ids(t), rows(t._table))})
    sent_ = tls("some bytes", **conns(900, 900, 900))
    sent_["counters"]["bytes_tx"] = 1; serve(SERVERS[0], sent_)
    t.refresh(); shown(t, "some bytes"); say(bytes=rows(t._table)[0][0])
    """)
    assert out["rows"] == {
        "all fail": "● Failing", "ended": "● Failed",
        "eight at once": "● Failing", "most went well": "● Running",
        "then the server went": "● Running", "nothing failed": "● Running",
        "no TLS": "● Running", "listens": "● Running"}
    assert out["bytes"] == "● Running"


def test_quick_clicks_on_stop_are_one_stop_and_one_message():
    out = run("""
    t = tab("Stateful TCP"); shown(t, "aaaa", "bbbb", "cccc")
    for _ in range(3):
        stop_button(t, "aaaa").click(); pump(.05)
    t.refresh(); pump(.3)                   # new rows, new buttons
    stop_button(t, "aaaa").click()
    during = [stop_button(t, s).isEnabled() for s in ("aaaa", "bbbb")]
    wait(lambda: BOXES); pump(.3)
    say(during=during, sent=len(sent(SERVERS[0], "stop")), boxes=BOXES,
        after=stop_button(t, "aaaa").isEnabled())
    t._on_stop_all(); wait(lambda: BOXES[-1][0] == "warning" and len(BOXES) > 2)
    say(all=BOXES[-1][2])
    """, """
    def gone(h):
        time.sleep(1); h.connection.shutdown(2); return {}
    SERVERS[0].answers[API + "stop"] = gone
    """)
    assert out["during"] == [False, True]
    assert out["sent"] == 1 and out["after"]
    assert out["boxes"] == [["warning", "Stop failed", "The server did not "
                             "answer. It is not known whether the session was "
                             "stopped."]]
    assert "whether the sessions were stopped" in out["all"]


def test_a_start_does_not_block_the_window_and_is_sent_once():
    out = run("""
    t = tab("Stateful TCP"); shown(t, "aaaa", "bbbb", "cccc")
    def fill(dlg):
        dlg._cli_dst_ip.setText("10.0.0.2"); button(dlg, "Start").click()
    modal(fill); start = time.monotonic(); t._on_start_clicked()
    took = time.monotonic() - start
    during = [t._start_btn.text(), t._start_btn.isEnabled()]
    t._start_btn.click(); pump(.1)
    second = app.activeModalWidget() is not None
    wait(lambda: t._start_btn.isEnabled())
    say(took=took, during=during, second=second, after=t._start_btn.text(),
        n=len(sent(SERVERS[0], "start")), boxes=BOXES)
    """, """
    def slow(_h):
        time.sleep(1.5); return {"session_id": "new", "role": "client"}
    SERVERS[0].answers[API + "start"] = slow
    """)
    assert out["took"] < 1.2
    assert out["during"] == ["Starting…", False] and not out["second"]
    assert out["after"] == "Start session…"
    assert out["n"] == 1 and out["boxes"] == []


def test_after_a_refusal_the_entries_are_still_there():
    out = run("""
    t = tab("Stateful TCP"); shown(t, "aaaa", "bbbb", "cccc")
    again = []
    def fill(dlg):
        dlg._cli_dst_ip.setText("10.0.0.77"); button(dlg, "Start").click()
    def look(dlg):
        again.append([dlg.windowTitle(), dlg._cli_dst_ip.text()])
        SERVERS[0].answers[API + "start"] = (403, {"error": "no"})
        button(dlg, "Start").click()
    modal(fill); t._on_start_clicked(); modal(look)
    wait(lambda: len(BOXES) == 2); pump(.3)
    say(again=again, boxes=BOXES, open=app.activeModalWidget() is not None,
        sent=[b["dst_ip"] for b in sent(SERVERS[0], "start")])
    """, """
    SERVERS[0].answers[API + "start"] = (400, {"error": "bad port"})
    """)
    assert len(out["again"]) == 1 and out["again"][0][1] == "10.0.0.77"
    assert "bad port" in out["boxes"][0][2]
    # A login that may not start does not get better by other settings.
    assert out["boxes"][1][:2] == ["warning", "Not Allowed"]
    assert not out["open"] and out["sent"] == ["10.0.0.77"] * 2


def test_the_start_dialog_fits_a_laptop():
    out = run("""
    t = tab("Stateful TCP"); sizes = {}
    def measure(high):
        Dialog._screen = lambda _s: QRect(0, 0, 1280, high)
        dlg = Dialog(t, server="TG 0 · 192.0.2.10"); dlg.show(); pump(.1)
        def now(name):
            pump(.1); ok = button(dlg, "Start")
            sizes[name] = [dlg.height(), dlg.rect().contains(
                ok.geometry().translated(ok.parent().mapTo(dlg, QPoint())))]
        now(f"client {high}"); dlg._cli_dst_ip.setText("127.0.0.1")
        dlg._tls_check.setChecked(True); now(f"all {high}")
        scroll = dlg._scroll.verticalScrollBar()
        sizes[f"bar {high}"] = scroll.maximum()
        dlg._tls_check.setChecked(False); dlg._role_server.setChecked(True)
        now(f"server {high}")
        spin = dlg._cli_dst_port; dlg._role_client.setChecked(True); pump(.1)
        before = spin.value(); at = QPoint(9, 9)
        app.sendEvent(spin, QWheelEvent(QPointF(at), QPointF(spin.mapToGlobal(at)),
            QPoint(), QPoint(0, -120), Qt.NoButton, Qt.NoModifier,
            Qt.NoScrollPhase, False))
        sizes[f"wheel {high}"] = spin.value() - before
        sizes["words"] = [f.placeholderText() for f in dlg.findChildren(QLineEdit)
                          if ".pem" in f.placeholderText()]
        dlg.close()
    measure(695); measure(2000)
    say(**sizes)
    """)
    for name in "client 695", "all 695", "server 695":
        high, ok_seen = out[name]
        assert ok_seen and high <= 695 - 40, name
    assert out["bar 695"] > 0 and out["bar 2000"] == 0
    assert out["server 2000"][0] < out["client 2000"][0] < out["all 2000"][0]
    assert out["wheel 695"] == 0
    assert out["words"] and all("on/the/server" in t for t in out["words"])
