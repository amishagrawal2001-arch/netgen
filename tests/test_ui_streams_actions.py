"""Start, Stop, Edit and Delete act on the streams that the user sees, and
a PCAP stream can be started again and again."""
import pytest

pytest.importorskip("PyQt5")
from tests.ui_streams import run  # noqa: E402


def test_rows_that_the_filter_hides_are_left_alone():
    out = run("""
w._stream_filter_input.setText("three"); pump(.6)
T.selectAll()
w.start_stream(); w.stop_stream(); w.copy_selected_stream()
say(shown=sids(), start=sent("start"), stop=sent("stop"),
    copied=[s["name"] for s in w.copied_streams])
w.remove_selected_stream(); pump(.3)
say(left=[s["stream_id"] for l in w.streams.values() for s in l])
T.selectRow(row("a1"))
w._stream_filter_input.setText("two"); pump(.6); BOXES.clear()
w.start_stream(); w.stop_stream(); w.edit_selected_stream()
w.remove_selected_stream()
say(boxes=[b[1] for b in BOXES], start2=sent("start"),
    left2=len(sids(False)))
""")
    assert out["shown"] == ["b3"] and out["copied"] == ["three"]
    assert out["start"] == out["start2"] == [[1, ["b3"]]]
    assert out["stop"] == [[1, ["b3"]]]
    assert out["left"] == ["a1", "a2", "b1", "b2"] and out["left2"] == 4
    assert out["boxes"] == ["No Selection"] * 4


def test_start_all_starts_what_the_table_shows():
    """With a port without streams selected it started those of all ports."""
    out = run("""
pick((0, 2)); say(shown=sids())
w.start_all_streams(); pump(.2); say(empty=sent("start"), said=BOXES[-1][2])
pick((1, 0)); w.start_all_streams(); pump(.3); say(one=sent("start"))
w.stop_all_streams(); pump(.3)
for s in SERVERS: s.asked.clear()
pick(); w._stream_filter_input.setText("two"); pump(.6)
w.start_all_streams(); pump(.3); say(filtered=sent("start"))
""")
    assert out["shown"] == [] and out["empty"] == []
    assert "no streams on the selected port" in out["said"]
    assert out["one"] == [[1, ["b1", "b2"]]]
    assert out["filtered"] == [[0, ["a2"]], [1, ["b2"]]]


@pytest.mark.parametrize("click", ("T.selectAll(); w.start_stream()", "w.start_all_streams()"))
def test_the_servers_send_together(click):
    """The receivers of the one are on the other, and what starts there takes
    packets from the streams that run already."""
    out = run("""
order = []
for n, s in enumerate(SERVERS):
    def ask(request, n=n):
        order.append((n, request.body.get("hold")))
        return started(request)
    s.answers["/api/traffic/start"] = ask
    s.answers["/api/traffic/go"] = lambda request, n=n: (order.append((n, "go " + request.body["hold"])), {})[1]
""" + click + """
pump(.5); say(order=order, boxes=[b[2] for b in BOXES]); order.clear()
w.stop_all_streams(); pump(.4); T.clearSelection(); T.selectRow(row("a1")); w.start_stream(); pump(.4); say(alone=order)
""")
    (first, one), (second, two), *gone = out["order"]
    assert [first, second] == [0, 1] and len(one) == len(two) == 32
    assert gone == [[0, "go " + one], [1, "go " + two]] and out["boxes"] == []
    assert out["alone"] == [[0, None]]


def test_restarted_streams_send_together():
    """One server after the other was asked, and the first sent already when the
    senders of the second started on the card that receives: 0.13 % were lost."""
    out = run("""
order = []
for n, s in enumerate(SERVERS):
    def ask(request, n=n):
        order.append((n, request.body.get("hold")))
        return {"restarted_streams": [{"stream_id": x["stream_id"], "status": "started"} for x in request.body["streams"]]}
    s.answers["/api/traffic/restart"] = ask
    s.answers["/api/traffic/go"] = lambda request, n=n: (order.append((n, "go " + request.body["hold"])), {})[1]
w.start_all_streams(); pump(.5); order.clear(); w.apply_stream(); pump(.5); say(order=order, boxes=[b[2] for b in BOXES])
""")
    asked, gone = out["order"][:3], out["order"][3:]      # one has streams on two ports
    assert [n for n, _hold in asked] == [0, 1, 1] and len({hold for _n, hold in asked}) == 3
    assert gone == [[n, "go " + hold] for n, hold in asked] and out["boxes"] == []


def test_the_client_waits_as_long_as_the_receivers_may_take():
    """After ten seconds it said that the streams could not be started. All of
    them ran: each receiver takes two seconds."""
    from traffic_client.stream_logic import _Together
    asked = []

    class Client:
        def _post_traffic_async(self, url, action, payload, timeout):
            asked.append((action, payload, timeout))

        def _pcap_time(self, stream):
            return 0
    _Together(Client(), False).start("one", {"streams": {"p": [{"stream_id": n} for n in range(6)]}})
    (action, payload, (connect, answer)), = asked
    assert action == "start" and "hold" not in payload
    assert connect == 10 and answer >= 6 * 10       # READY_WITHIN_S of utils/dpdk_rx_worker.py


def test_start_all_names_the_server_that_is_away():
    out = run("""
w.server_interfaces[1]["online"] = False
w.start_all_streams(); pump(.3)
say(start=sent("start"), boxes=BOXES)
""")
    assert out["start"] == [[0, ["a1", "a2"]]]
    assert "three" in out["boxes"][-1][2] or "TG 1" in out["boxes"][-1][2]


PCAP = """
FILE = TMP + "/mine.pcap"
open(FILE, "wb").write(b"1234")
STREAMS.clear()
STREAMS["TG 1 - Port: ens1f0np0"] = [stream(
    "b1", "one", ps={"L3": "None", "L4": "None"}, pcap_stream={
        "pcap_enabled": True, "pcap_file_path": FILE, "pcap_loop_count": "1"})]
write_session()
for s in SERVERS:
    s.answers["/api/pcap/upload"] = {"filepath": "/srv/up/mine.pcap"}
"""
PATHS = """
def paths():
    '''The file of each stream that the server got, in order.'''
    return [s["pcap_stream"]["pcap_file_path"]
            for m, p, b in SERVERS[1].asked
            if p in ("/api/traffic/start", "/api/traffic/restart")
            for l in (b["streams"].values() if isinstance(b["streams"], dict)
                      else [b["streams"]]) for s in l]
"""


def test_a_pcap_stream_starts_again_and_again():
    """The path of the file on the server took the place of the user's own."""
    out = run(PATHS + """
for start in (w.start_stream, w.start_stream, w.start_all_streams,
              w.start_all_streams):
    T.selectRow(0); start(); pump(.2)
    T.selectRow(0); w.stop_stream(); pump(.2)
say(paths=paths(), mine=model("b1")["pcap_stream"]["pcap_file_path"] == FILE,
    boxes=BOXES)
""", PCAP, rows=1)
    assert out["paths"] == ["/srv/up/mine.pcap"] * 4
    assert out["mine"] and out["boxes"] == []


def test_a_pcap_stream_is_sent_after_edit_and_apply():
    out = run(PATHS + """
from traffic_client.dpdk_menu_actions import _DpdkApiWorker as Worker
run = Worker.run
def slow_to_end(worker):
    run(worker); time.sleep(.3)     # its answer is there before it has ended
Worker.run = slow_to_end
def save():
    d = app.activeModalWidget()
    d.buttons.button(QDialogButtonBox.Ok).click()
QTimer.singleShot(1500, save)
T.selectRow(0); w.edit_selected_stream(); pump(.7)
say(top=model("b1")["pcap_stream"]["pcap_file_path"] == FILE)
T.selectRow(0); w.start_stream(); pump(.3); say(started=paths())
w.apply_stream(); pump(.6); say(applied=paths(),
    mine=model("b1")["pcap_stream"]["pcap_file_path"] == FILE)
open(TMP + "/second.pcap", "wb").write(b"5678")
model("b1")["pcap_stream"]["pcap_file_path"] = TMP + "/second.pcap"
SERVERS[1].answers["/api/pcap/upload"] = {"filepath": "/srv/up/second.pcap"}
w.apply_stream(); pump(.6); say(changed=paths()[2:], boxes=BOXES)
""", PCAP, rows=1)
    assert out["top"] and out["mine"]
    assert out["started"] == ["/srv/up/mine.pcap"]
    assert out["applied"] == ["/srv/up/mine.pcap"] * 2
    assert out["changed"] == ["/srv/up/second.pcap"]
    assert out["boxes"] == []


def test_right_click_and_double_click_on_a_stream():
    out = run("""
menus = []
def choose(text):
    def run(menu, *a):
        menus.append({a.text(): a.isEnabled() for a in menu.actions() if a.text()})
        return next((a for a in menu.actions() if a.text() == text), None)
    QMenu.exec_ = run
def at(r, c=1):
    return T.visualItemRect(T.item(r, c)).center()
def right(sid, text):
    choose(text); T.customContextMenuRequested.emit(at(row(sid))); pump(.2)
right("b1", None); right("b1", "Start"); right("b1", "Stop")
T.selectAll(); right("b3", "Copy")        # a row of the selection keeps it
say(menus=menus, start=sent("start"), stop=sent("stop"),
    copied=len(w.copied_streams))
choose(None)
T.customContextMenuRequested.emit(QPoint(5, T.viewport().height() - 2))
say(below=menus[-1])
opened = []
w.edit_selected_stream = lambda: opened.append(sids()[T.currentRow()])
def double(sid, c):
    p = at(row(sid), c)
    QTest.mouseClick(T.viewport(), Qt.LeftButton, pos=p)
    QTest.mouseDClick(T.viewport(), Qt.LeftButton, pos=p); pump(.1)
T.selectRow(row("a1"))
double("b2", 1); double("b3", 0); double("a2", 2)
say(opened=opened, typing=T.state() == T.EditingState)
""")
    names = ["Start", "Stop", "Edit...", "Copy", "Paste", "Test Report...", "Delete..."]
    assert list(out["menus"][0]) == names
    assert [n for n in names if not out["menus"][0][n]] == ["Paste"]
    assert out["start"] == [[1, ["b1"]]] and out["stop"] == [[1, ["b1"]]]
    assert out["copied"] == 5
    assert [n for n in names if out["below"][n]] == ["Paste"]
    assert out["opened"] == ["b2", "b3"]
