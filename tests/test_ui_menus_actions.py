"""The entries of the menus: capture, devices to a file, copy and paste,
RFC 2544, and windows that are closed while they still ask the server."""
import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402

START = """
def entry(text):
    return [a for a in w.findChildren(QAction) if a.text() == text][0]

def select(server, port=None):
    w.server_tree.clearSelection()
    top = w.server_tree.topLevelItem(server)
    w.server_tree.setCurrentItem(top if port is None else top.child(port))

def slow(seconds, answer):
    def later(_request):
        time.sleep(seconds)
        return answer
    return later

def asked(path, server=0):
    return [a for a in SERVERS[server].asked if a[1] == path]
"""
TWO = """
SERVERS.append(Server())
with open(os.path.join(TMP, "session.json"), "w") as f:
    json.dump({"servers": [{"tg_id": n, "address": s.url, "online": True,
        "interfaces": [port("ens1f0np0"), port("enp160s0f0np0")]}
        for n, s in enumerate(SERVERS)], "streams": {}, "devices": {}}, f)
ARGS = {}
"""


def client(code, before=""):
    return run_client(START + code, before=before)


# ── packet capture ──────────────────────────────────────────────────

CAPTURE = """
CAPTURING = {}
def start(request):
    port = request.body["interface"]
    if port in CAPTURING:
        return 400, {"error": "Capture already running"}
    CAPTURING[port] = f"/captures/{port}_capture.pcap"
    return {"message": "Capture started", "filepath": CAPTURING[port]}
def stop(request):
    path = CAPTURING.pop(request.body["interface"], None)
    if not path:
        return 400, {"error": "No capture running on interface"}
    return {"message": "Capture stopped", "filepath": path}
SERVERS[0].answers.update({"/api/capture/start": start, "/api/capture/stop": stop,
                           "/api/capture/download": {"it": "is the file"}})
SAVE_AS = [""]
QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (SAVE_AS[0], ""))
"""
MENU = """
def entries():
    return [w.start_capture_action.isEnabled(), w.stop_capture_action.isEnabled(),
            w.save_capture_action.isEnabled()]
def start_capture():
    select(0, 0); w.start_capture_action.trigger()
    return wait(lambda: w.capturing_interface or BOXES, 5)
def stop_capture():
    w.stop_capture_action.trigger()
    return wait(lambda: w.start_capture_action.isEnabled(), 5)
"""


def test_a_slow_server_does_not_freeze_the_window_while_capturing():
    out = client(MENU + """
select(0, 0)
t = time.monotonic(); w.start_capture_action.trigger()
to_start = time.monotonic() - t; meanwhile = entries()
wait(lambda: w.capturing_interface, 5)
t = time.monotonic(); w.stop_capture_action.trigger(); to_stop = time.monotonic() - t
wait(lambda: w.start_capture_action.isEnabled(), 5)
say(start=to_start, stop=to_stop, meanwhile=meanwhile, after=entries())
""", CAPTURE + """
SERVERS[0].answers["/api/capture/start"] = lambda r: (time.sleep(1), start(r))[1]
SERVERS[0].answers["/api/capture/stop"] = lambda r: (time.sleep(1), stop(r))[1]
""")
    assert out["start"] < .5 and out["stop"] < .5
    assert out["meanwhile"] == [False, False, False]   # no second click
    assert out["after"] == [True, False, True]


def test_a_capture_that_the_server_lost_can_be_started_again():
    out = client(MENU + """
start_capture(); CAPTURING.clear(); del BOXES[:]     # the server was restarted
stop_capture(); first = list(BOXES), entries(); del BOXES[:]
start_capture()
say(first=first, again=w.capturing_interface, boxes=BOXES)
""", CAPTURE)
    (boxes, entries) = out["first"]
    assert entries == [True, False, True]
    assert "not capturing on ens1f0np0 any more" in boxes[0][2]
    assert out["again"] == "ens1f0np0" and out["boxes"][0][1] == "Capture Started"


def test_the_last_capture_can_be_saved_after_a_cancel():
    out = client(MENU + """
start_capture(); stop_capture(); cancelled = entries(), asked("/api/capture/download")
SAVE_AS[0] = os.path.join(TMP, "no", "folder.pcap"); del BOXES[:]
w.save_capture_action.trigger(); wait(lambda: BOXES, 5); failed = list(BOXES), entries()
SAVE_AS[0] = os.path.join(TMP, "good.pcap"); del BOXES[:]
w.save_capture_action.trigger(); wait(lambda: BOXES, 5)
say(cancelled=cancelled, failed=failed, boxes=BOXES, file=open(SAVE_AS[0]).read())
""", CAPTURE)
    assert out["cancelled"] == [[True, False, True], []]
    boxes, entries = out["failed"]
    assert entries == [True, False, True] and "No such file" in boxes[0][2]
    assert out["file"] == '{"it": "is the file"}'
    assert out["boxes"][0][1] == "Download Complete"


def test_a_capture_from_before_the_start_of_the_client_can_be_stopped():
    out = client(MENU + """
start_capture(); said = list(BOXES), entries()
SAVE_AS[0] = os.path.join(TMP, "old.pcap")
stop_capture(); wait(lambda: os.path.exists(SAVE_AS[0]), 5)
say(said=said, left=CAPTURING, saved=os.path.exists(SAVE_AS[0]))
""", CAPTURE + 'CAPTURING["ens1f0np0"] = "/captures/old.pcap"\n')
    boxes, entries = out["said"]
    assert entries == [False, True, False] and "already capturing" in boxes[0][2]
    assert out["left"] == {} and out["saved"]


def test_a_refusal_is_told_in_the_words_of_the_server():
    out = client(MENU + """
start_capture(); wait(lambda: BOXES, 5)
say(boxes=BOXES, entries=entries())
""", CAPTURE + """
SERVERS[0].answers["/api/capture/start"] = 403, {"error": "this needs the role operator"}
""")
    assert "this needs the role operator" in out["boxes"][0][2]
    assert out["entries"] == [True, False, False]


def test_a_server_that_is_gone_does_not_block_the_next_capture():
    out = client(MENU + """
start_capture(); SERVERS[0].http.shutdown(); SERVERS[0].http.server_close(); del BOXES[:]
w.stop_capture_action.trigger(); wait(lambda: BOXES, 8); gone = list(BOXES), entries()
select(1, 1); w.start_capture_action.trigger()
wait(lambda: w.capturing_interface == "enp160s0f0np0", 5)
say(gone=gone, server=w.capture_client.server_url == SERVERS[1].url, entries=entries())
""", TWO + CAPTURE + "SERVERS[1].answers.update({'/api/capture/start': start})\n")
    boxes, entries = out["gone"]
    assert "could not be stopped" in boxes[0][2] and entries == [True, True, False]
    assert out["server"] and out["entries"] == [False, True, False]
