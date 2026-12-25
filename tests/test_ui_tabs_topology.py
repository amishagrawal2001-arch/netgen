"""The Topology tab in the whole window: what it shows, of which server, and
what stays when a device changes its state."""
import textwrap

import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402

DEVICES = """
from datetime import datetime, timezone
def dev(n, *protocols, **more):
    return dict({"device_id": f"d{n}", "device_name": f"device{n}",
                 "server_interface": "ens1f0np0", "status": "Running",
                 "mac_address": f"02:00:00:00:00:{n:02x}",
                 "ipv4_address": f"10.0.0.{n}", "ipv4_mask": "24",
                 "ipv6_address": f"2001:db8::{n}", "arp_status": "Resolved",
                 "dhcp_state": "Unknown", "dhcp_mode": "", "dhcp_running": False,
                 "protocols": list(protocols)}, **more)

class Live:
    '''The event stream: now and then a heartbeat, and what emit() sends.'''
    def __init__(self):
        self.readers = []
    def __call__(self, h):
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream")
        h.send_header("Transfer-Encoding", "chunked")
        h.end_headers()
        self.readers.append(h)
        self.send(h, "hello")
        while h in self.readers:
            time.sleep(.05)
        return 200, {}
    def send(self, h, kind):
        data = f"event: {kind}\\ndata: {{}}\\n\\n".encode()
        try:
            h.wfile.write(b"%x\\r\\n%s\\r\\n" % (len(data), data)); h.wfile.flush()
        except OSError:
            self.readers.remove(h)
    def emit(self):
        for h in list(self.readers):
            self.send(h, "state_transition")

PATH = "/api/device/database/devices"
LIVE = []
def serve(server, *devices):
    server.answers[PATH] = {"devices": list(devices)}
    for d in devices:
        server.answers[f"{PATH}/{d['device_id']}"] = d
        server.answers[f"{PATH}/{d['device_id']}/history"] = {"history": []}
    LIVE.append(Live()); server.answers["/api/events/stream"] = LIVE[-1]

def asked(server, path=PATH):
    return sum(1 for _m, p, _b in server.asked if p == path)

def card_at(t, did):
    return t._view.mapFromScene(t._cards[did].sceneBoundingRect().center())

def click(t, did):
    QTest.mouseClick(t._view.viewport(), Qt.LeftButton, Qt.NoModifier,
                     card_at(t, did))

def move(t, to):
    view = t._view.viewport()
    app.sendEvent(view, QMouseEvent(QEvent.MouseMove, QPointF(to),
                  QPointF(view.mapToGlobal(to)), Qt.NoButton, Qt.LeftButton,
                  Qt.NoModifier))

def drag(t, did, dx, dy, drop=True):
    start = card_at(t, did)
    QTest.mousePress(t._view.viewport(), Qt.LeftButton, Qt.NoModifier, start)
    for part in (.3, .6, 1):
        move(t, start + QPoint(int(dx * part), int(dy * part)))
    if drop:
        QTest.mouseRelease(t._view.viewport(), Qt.LeftButton, Qt.NoModifier,
                           start + QPoint(dx, dy))

def places(t):
    return {d: [c.pos().x(), c.pos().y()] for d, c in t._cards.items()}

def covered(t):
    '''Pairs of cards that lie on each other.'''
    cards = sorted(t._cards.items())
    return [(a, b) for i, (a, ca) in enumerate(cards) for b, cb in cards[i + 1:]
            if ca.sceneBoundingRect().adjusted(2, 2, -2, -2).intersects(
                cb.sceneBoundingRect().adjusted(2, 2, -2, -2))]

def panel(t):
    return " ".join(l.text() for l in t._panel.findChildren(QLabel))

def choose(n):
    w.server_tree.setCurrentItem(w.server_tree.topLevelItem(n))

serve(SERVERS[0], dev(1, "BGP", bgp_ipv4_state="Established"),
      dev(2, "OSPF"), dev(3))
"""

TWO = """
SERVERS.append(Server())
serve(SERVERS[1], dev(21), dev(22))
def dead():
    import socket
    s = socket.socket(); s.bind(("127.0.0.1", 0))
    return f"http://127.0.0.1:{s.getsockname()[1]}"
json.dump({"servers": [{"tg_id": n, "address": a, "interfaces": [],
                        "online": True} for n, a in enumerate(
                            [s.url for s in SERVERS] + [dead()])],
           "streams": {}, "devices": {}}, open(TMP + "/session.json", "w"))
ARGS = {}
"""


def run(code, *more):
    return run_client(code, before=DEVICES + "".join(map(textwrap.dedent, more)))


def test_a_late_history_does_not_end_the_client():
    """The answer went into a label that was gone, and PyQt ended the
    program."""
    out = run("""
    t = tab("Topology"); wait(lambda: len(t._cards) == 3)
    click(t, "d1"); pump(.1); click(t, "d2"); pump(1.2)
    second = "device2" in panel(t)
    # The same with a state change of another device in between.
    click(t, "d1"); pump(.1); LIVE[0].emit(); pump(2.2)
    say(second=second, first="device1" in panel(t))
    """, """
    def slow(_h):
        time.sleep(.6)
        return {"history": [{"protocol": "bgp", "state": "Idle"}]}
    for d in "d1", "d2":
        SERVERS[0].answers[f"{PATH}/{d}/history"] = slow
    """)
    assert out["second"] and out["first"]


def test_a_change_while_the_viewer_is_open_does_not_end_the_client():
    """The card of the double click was gone when the viewer closed."""
    out = run("""
    t = tab("Topology"); wait(lambda: len(t._cards) == 3)
    seen = []
    def reading():
        dlg = app.activeModalWidget()
        if dlg is None:
            return QTimer.singleShot(100, reading)
        seen.append(dlg.windowTitle()); before = asked(SERVERS[0]); LIVE[0].emit()
        def close():
            seen.append(asked(SERVERS[0]) > before); dlg.close()
        QTimer.singleShot(1500, close)
    QTimer.singleShot(100, reading)
    at = card_at(t, "d1"); view = t._view.viewport()
    QTest.mouseClick(view, Qt.LeftButton, Qt.NoModifier, at)
    QTest.mouseDClick(view, Qt.LeftButton, Qt.NoModifier, at)
    wait(lambda: len(seen) == 2); pump(.3)
    say(seen=seen)
    """)
    assert out["seen"] == ["Device config — device1", True]


def test_the_window_stays_usable_while_the_viewer_loads():
    out = run("""
    t = tab("Topology"); wait(lambda: len(t._cards) == 3)
    at = card_at(t, "d1"); view = t._view.viewport(); start = time.monotonic()
    QTest.mouseClick(view, Qt.LeftButton, Qt.NoModifier, at)
    QTest.mouseDClick(view, Qt.LeftButton, Qt.NoModifier, at)
    app.processEvents()
    blocked, words = time.monotonic() - start, t._info_label.text()
    text = []
    def close():
        dlg = app.activeModalWidget()
        if dlg is None:
            return QTimer.singleShot(50, close)
        text.append(dlg.findChild(QTextEdit).toPlainText()); dlg.close()
    close(); wait(lambda: text)
    say(blocked=blocked, words=words, text=text, after=t._info_label.text())
    """, """
    def slow(_h):
        time.sleep(1); return {"device_name": "device1", "all": "of it"}
    SERVERS[0].answers[PATH + "/d1"] = slow
    """)
    assert out["blocked"] < .7
    assert "device1" in out["words"] and "device1" not in out["after"]
    assert "of it" in out["text"][0]


def test_closing_the_window_does_not_wait_for_the_event_stream():
    """It hung until the next heartbeat, up to 15 s."""
    out = run("""
    w.devices_tab._ensure_sse_worker()
    t = tab("Topology"); wait(lambda: len(LIVE[0].readers) == 2); pump(.2)
    workers = [t._sse_worker, w.devices_tab._sse_workers[SERVERS[0].url]]
    start = time.monotonic(); w.close(); took = time.monotonic() - start
    say(readers=len(workers), took=took,
        running=[x.isRunning() for x in workers])
    """)
    assert out["took"] < 3
    assert out["running"] == [False, False]


def test_a_live_change_keeps_places_zoom_and_the_chosen_device():
    out = run("""
    t = tab("Topology"); wait(lambda: len(t._cards) == 3)
    click(t, "d2"); pump(.1)
    drag(t, "d1", 90, 40); pump(.1)
    click(t, "d2"); t._view.zoom_in(); t._view.zoom_in(); pump(.2)
    now = lambda: [places(t), [t._view.transform().m11(),
                               t._view.horizontalScrollBar().value(),
                               t._view.verticalScrollBar().value()],
                   [d for d, c in t._cards.items() if c.isSelected()]]
    before = now()
    d = dev(1, "BGP", bgp_ipv4_state="Idle"); e = dev(2, "OSPF", ospf_state="Init")
    SERVERS[0].answers[PATH] = {"devices": [d, e, dev(3)]}
    LIVE[0].emit(); wait(lambda: t._rows_cache[0]["bgp_ipv4_state"] == "Idle")
    pump(.3)
    say(before=before, after=now(), words=panel(t))
    """)
    assert out["before"] == out["after"]
    assert out["after"][2] == ["d2"]
    assert "device2" in out["words"] and "Init" in out["words"]


def test_a_picture_is_not_drawn_anew_under_a_dragged_card():
    out = run("""
    t = tab("Topology"); wait(lambda: len(t._cards) == 3)
    first = places(t)["d1"]; card = t._cards["d1"]
    drag(t, "d1", 60, 30, drop=False); LIVE[0].emit(); pump(1.6)
    same = t._cards["d1"] is card
    at = card_at(t, "d1"); before = asked(SERVERS[0])
    QTest.mouseRelease(t._view.viewport(), Qt.LeftButton, Qt.NoModifier, at)
    dropped = places(t)["d1"]
    wait(lambda: asked(SERVERS[0]) > before); pump(.3)
    say(first=first, same=same, dropped=dropped, after=places(t)["d1"],
        drawn=t._cards["d1"] is not card)
    """)
    assert out["same"] and out["drawn"]
    assert out["dropped"] != out["first"] and out["after"] == out["dropped"]


def test_it_loads_by_itself_and_follows_the_chosen_server():
    out = run("""
    choose(0); pump(1.5)
    t = tab("Topology"); wait(lambda: t._cards, 2); pump(.4)
    zero = sorted(t._cards), t._info_label.text()
    choose(1); wait(lambda: "d21" in t._cards); pump(.5)
    one = sorted(t._cards), t._info_label.text()
    hears = [len(live.readers) for live in LIVE]
    before = [asked(s) for s in SERVERS]
    LIVE[0].emit(); pump(1.2); LIVE[1].emit(); pump(1.2)
    after = [asked(s) for s in SERVERS]
    choose(2); wait(lambda: not t._cards, 4)
    say(zero=zero, one=one, hears=hears,
        asked=[b - a for a, b in zip(before, after)],
        dead=[sorted(t._cards), t._info_label.text(), t._info_label.toolTip()])
    """, TWO)
    assert out["zero"][0] == ["d1", "d2", "d3"]
    assert out["zero"][1].startswith("TG 0 · 127.0.0.1: 3 device")
    assert out["one"][0] == ["d21", "d22"]
    assert out["one"][1].startswith("TG 1 ")
    assert out["hears"][1] == 1
    # Only the shown server's events draw the picture anew.
    assert out["asked"][1] == 1
    assert out["dead"][0] == []
    assert out["dead"][1].startswith("TG 2 ")
    assert "does not answer" in out["dead"][1]
    assert "Error" in out["dead"][2]


def test_a_late_answer_of_another_server_is_not_shown():
    out = run("""
    choose(0); t = tab("Topology"); wait(lambda: len(t._cards) == 3)
    SERVERS[0].answers[PATH] = slow; choose(1); pump(.2); choose(0)
    seen = set()
    for _ in range(40):
        pump(.05); seen.update(t._cards)
    say(asked=asked(SERVERS[1]), seen=sorted(seen), words=t._info_label.text())
    """, TWO, """
    late = {s.url[7:]: s.answers[PATH] for s in SERVERS}
    def slow(h):
        time.sleep(.6); return late[h.headers["Host"]]
    SERVERS[1].answers[PATH] = slow
    """)
    assert out["asked"] and out["seen"] == ["d1", "d2", "d3"]
    assert out["words"].startswith("TG 0 ")


def test_live_changes_wait_while_the_tab_is_hidden():
    out = run("""
    t = tab("Topology"); wait(lambda: len(t._cards) == 3); pump(.3)
    tab("Streams"); pump(.2); card = t._cards["d1"]
    LIVE[0].emit(); pump(1.3); hidden = t._cards["d1"] is card
    tab("Topology"); pump(.6)
    say(hidden=hidden, shown=t._cards["d1"] is not card)
    """)
    assert out["hidden"] and out["shown"]


def test_a_change_during_a_fetch_is_not_lost():
    out = run("""
    t = tab("Topology"); wait(lambda: len(t._cards) == 3); pump(.3)
    t.refresh(); pump(.1)
    SERVERS[0].answers[PATH] = {"devices": [dev(1), dev(2), dev(3), dev(4)]}
    t.refresh(); wait(lambda: len(t._cards) == 4, 3)
    say(n=len(t._cards))
    """, """
    late = [dev(1), dev(2), dev(3)]
    def slow(_h):
        time.sleep(.3); return {"devices": late}
    SERVERS[0].answers[PATH] = slow
    """)
    assert out["n"] == 4


def test_peerings_addresses_and_protocols_are_those_of_the_devices():
    out = run("""
    t = tab("Topology"); wait(lambda: t._cards); click(t, "d1"); pump(.4)
    lines = [e.data(0)[1:3] for e in t._edges]
    chips = {d: [i.toPlainText().split()[0] for i in c.childItems()
                 if isinstance(i, QGraphicsTextItem)][1:]
             for d, c in t._cards.items()}
    say(lines=lines, chips=chips, words=panel(t))
    click(t, "d3"); pump(.4); say(third=panel(t))
    click(t, "d4"); pump(.4); say(fourth=panel(t))
    """, """
    os.environ["TZ"] = "America/Los_Angeles"; time.tzset()
    serve(SERVERS[0],
        dev(1, "BGP", bgp_ipv4_state="Established", bgp_config={
            "bgp_asn": "65001", "bgp_remote_asn": "65002",
            "bgp_neighbor_ipv4": "10.0.0.254, 10.0.0.2"}),
        dev(2, "BGP", "OSPF", ospf_config={"area_id": "0.0.0.7"}, bgp_config={
            "bgp_asn": "65002", "bgp_neighbor_ipv6": "2001:DB8:0::4"}),
        dev(3, "IS-IS", isis_state="Up"),
        dev(4, "DHCP", dhcp_mode="client", dhcp_state="Leased"))
    SERVERS[0].answers[PATH + "/d1/history"] = {"history": [
        {"protocol": "bgp", "state": "Established",
         "timestamp": "2026-01-15T20:30:00.123456+00:00"}]}
    """)
    assert out["lines"] == [["d1", "d2"], ["d2", "d4"]]
    assert out["chips"]["d1"] == ["ETH", "IPv4", "IPv6", "BGP"]
    assert out["chips"]["d3"][3:] == ["ISIS"]
    assert out["chips"]["d4"][3:] == ["DHCP"]
    for text in ("10.0.0.1", "2001:db8::1", "65001", "65002", "10.0.0.254",
                 "2026-01-15 12:30:00"):
        assert text in out["words"], text
    assert "DHCP" not in out["words"] and "ISIS" not in out["words"]
    assert "ISIS" in out["third"] and "DHCP" not in out["third"]
    assert "Leased" in out["fourth"]


def test_no_card_covers_another_also_after_a_new_start():
    out = run("""
    t = tab("Topology"); wait(lambda: len(t._cards) == 4); pump(.2)
    first = covered(t)
    drag(t, "d2", 200, 60); pump(.1); put = places(t)["d2"]
    w.close()
    # The server lists the newest first.
    SERVERS[0].answers[PATH]["devices"].insert(0, dev(9))
    again = TrafficGeneratorClient(server_url=SERVERS[0].url,
                                   server_explicitly_provided=True)
    again.resize(1440, 900); again.show(); u = again.topology_tab
    again.tab_widget.setCurrentWidget(u); wait(lambda: len(u._cards) == 5)
    second, kept = covered(u), places(u)["d2"]
    u._reset_layout(); pump(.1)
    say(first=first, put=put, second=second, kept=kept, reset=covered(u),
        back=places(u)["d2"] != put)
    """, """
    serve(SERVERS[0], dev(1, "BGP", "OSPF", "IS-IS"), dev(2), dev(3, "BGP"),
          dev(4))
    """)
    assert out["first"] == [] and out["second"] == [] and out["reset"] == []
    assert out["kept"] == out["put"] and out["back"]


@pytest.mark.parametrize("layout", ["hierarchical", "circular"])
def test_a_card_dragged_a_little_is_not_covered_later(layout):
    """The others change their places when a device comes or goes."""
    out = run("""
    t = tab("Topology"); wait(lambda: len(t._cards) == 3); pump(.2)
    t._layout_combo.setCurrentIndex(t._layout_combo.findData(LAYOUT)); pump(.2)
    drag(t, "d2", 25, 4); pump(.1); put = places(t)["d2"]
    # The server lists the newest first.
    more = [dev(9, "BGP", "OSPF"), dev(1), dev(2), dev(3)]
    seen = []
    for devices in more, more[:3], more[1:3], more[2:3], more[:1] + more[2:]:
        SERVERS[0].answers[PATH] = {"devices": devices}
        t.refresh(); wait(lambda: len(t._cards) == len(devices)
                          and t._fetch_worker is None)
        seen.append([covered(t), places(t)["d2"] == put])
    say(moved=put, seen=seen)
    """, f"\nLAYOUT = {layout!r}\n")
    assert out["seen"] == [[[], True]] * 5


def test_a_text_marked_in_the_panel_stays_while_nothing_in_it_changes():
    out = run("""
    t = tab("Topology"); wait(lambda: len(t._cards) == 3); pump(.2)
    click(t, "d2"); pump(.5)
    def label(text):
        return next(l for l in t._panel.findChildren(QLabel) if text in l.text())
    label("10.0.0.2").setSelection(4, 7); marked = label("10.0.0.2").selectedText()
    def change(**more):
        before = asked(SERVERS[0], PATH + "/d2/history")
        SERVERS[0].answers[PATH] = {"devices": [
            dev(1, "BGP", bgp_ipv4_state="Idle"), dev(2, "OSPF", **more), dev(3)]}
        LIVE[0].emit()
        wait(lambda: asked(SERVERS[0], PATH + "/d2/history") > before); pump(.3)
    change(); same = label("10.0.0.2").selectedText()
    SERVERS[0].answers[PATH + "/d2/history"] = {"history": [
        {"protocol": "ospf", "state": "Full"}]}
    change(ospf_state="Init"); other = label("10.0.0.2").selectedText()
    say(marked=marked, same=same, other=other, words=panel(t))
    change(ipv4_address="10.0.0.77"); say(then=panel(t))
    """)
    assert out["marked"] and out["same"] == out["other"] == out["marked"]
    assert "Init" in out["words"] and "Full" in out["words"]
    assert "10.0.0.77" in out["then"] and "10.0.0.2<" not in out["then"]


def test_twenty_devices_on_a_port_can_be_zoomed_and_reached():
    out = run("""
    t = tab("Topology"); wait(lambda: len(t._cards) == 20); pump(.3)
    def wheel(delta):
        view = t._view.viewport(); at = QPoint(200, 200)
        app.sendEvent(view, QWheelEvent(QPointF(at), QPointF(view.mapToGlobal(at)),
            QPoint(), QPoint(0, delta), Qt.NoButton, Qt.NoModifier,
            Qt.NoScrollPhase, False))
        return t._view.transform().m11()
    fit = t._view.transform().m11(); view = t._view.viewport().rect()
    last = max(t._cards.values(), key=lambda c: c.pos().y())
    seen = view.contains(t._view.mapFromScene(last.sceneBoundingRect()).boundingRect())
    out_, in_ = wheel(-120), wheel(120)
    for _ in range(40): top = wheel(120)
    say(fit=fit, seen=seen, out=out_, zoomed=in_, top=top, down=wheel(-120))
    """, """
    serve(SERVERS[0], *[dev(n, "BGP", "OSPF") for n in range(1, 21)])
    """)
    assert out["fit"] < .2, "the case that is tested here"
    assert out["seen"]
    assert out["out"] == out["fit"] and out["zoomed"] > out["fit"]
    assert out["top"] <= 6 and out["down"] < out["top"]


def test_a_long_address_stays_in_its_card():
    out = run("""
    t = tab("Topology"); wait(lambda: t._cards); card = t._cards["d1"]
    texts = [i for i in card.childItems() if isinstance(i, QGraphicsTextItem)]
    say(right=max(i.pos().x() + i.boundingRect().width() for i in texts),
        width=card.WIDTH, tip=card.toolTip())
    """, """
    LONG = "2001:db8:1111:2222:3333:4444:5555:6666"
    serve(SERVERS[0], dev(1, ipv6_address=LONG))
    """)
    assert out["right"] <= out["width"]
    assert "2001:db8:1111:2222:3333:4444:5555:6666" in out["tip"]


def test_a_server_that_goes_away_does_not_make_the_window_wider():
    out = run("""
    w.resize(100, 100); pump(.3); sizes = [w.width()]
    for name in "Topology", "L2 Emulation", "Stateful TCP":
        page = tab(name); pump(.3); page.refresh(); pump(.8)
        sizes.append(w.width())
        say(**{name: [page._info_label.text(), page._info_label.toolTip()]})
    say(sizes=sizes)
    """, """
    SERVERS[0].answers.update({p: (500, {"error": "x" * 180}) for p in (
        PATH, "/api/l2/sessions", "/api/stateful_tcp/sessions")})
    """)
    assert out["sizes"] == out["sizes"][:1] * 4
    for name in "Topology", "L2 Emulation", "Stateful TCP":
        text, tip = out[name]
        assert "HTTP 500" in text and len(text) < 120, (name, text)
        assert "500" in tip
