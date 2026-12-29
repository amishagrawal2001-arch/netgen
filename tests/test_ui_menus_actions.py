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


def test_a_capture_needs_one_port():
    """Of several selected ports it took one without a word. Now the window of
    all captures opens with them."""
    out = client(MENU + """
def said(*what):
    del BOXES[:]; w.server_tree.clearSelection()
    for item in what: item.setSelected(True)
    w.start_capture_action.trigger(); pump(.4)
    return [b[1] for b in BOXES] + [b[2].split(", ")[-1] for b in BOXES]
top = w.server_tree.topLevelItem(0)
say(none=said(), server=said(top), two=said(top.child(0), top.child(1)),
    ports=w._captures_window.ports.text(), asked=asked("/api/capture/start"), entries=entries())
""", CAPTURE)
    assert out["none"][0] == "No Port Selected"
    assert out["server"] == ["Select a Port", "not a server."]
    assert out["two"] == [] and out["ports"] == "TG 0 - ens1f0np0, TG 0 - enp160s0f0np0"
    assert out["asked"] == [] and out["entries"] == [True, False, False]


def test_the_menu_says_which_port_is_captured():
    out = client(MENU + """
start_capture(); during = w.stop_capture_action.text()
stop_capture(); say(during=during, after=w.stop_capture_action.text())
""", CAPTURE)
    assert out == {"during": "Stop Packet Capture (ens1f0np0)",
                   "after": "Stop Packet Capture", "stderr": out["stderr"]}


def test_an_empty_or_a_broken_capture_is_told():
    """It said "Capture stopped" and saved a file without packets."""
    out = client(MENU + """
RESULT = {"message": "Capture stopped", "filepath": "/captures/a.pcap", "packets": 0}
SERVERS[0].answers["/api/capture/stop"] = lambda r: RESULT
SAVE_AS[0] = os.path.join(TMP, "a.pcap")
def result(**changes):
    RESULT.update(changes); del BOXES[:]; start_capture(); del BOXES[:]
    stop_capture(); pump(.5); CAPTURING.clear()
    return [b[1:] for b in BOXES], os.path.exists(SAVE_AS[0])
say(empty=result(), empty_ended=result(ended="the disk is almost full"),
    ended=result(packets=5), good=result(ended=None), lost=result(dropped=1200))
""", CAPTURE)
    (box,), saved = out["empty"]
    assert box[0] == "Nothing Captured" and "DPDK" in box[1] and not saved
    (box,), saved = out["empty_ended"]
    assert "ended by itself: the disk is almost full" in box[1] and not saved
    boxes, _ = out["lost"]
    assert boxes[0][0] == "Packets Lost" and "has 5 packets. 1,200 more came too fast" in boxes[0][1]
    boxes, saved = out["ended"]
    assert [b[0] for b in boxes] == ["Capture Ended", "Download Complete"] and saved
    assert [b[0] for b in out["good"][0]] == ["Download Complete"]


# ── devices to and from a file ──────────────────────────────────────

def test_devices_are_exported_from_the_selected_server():
    out = client("""
path = os.path.join(TMP, "devices.json")
QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (path, ""))
select(1)
t = time.monotonic(); w.export_devices_to_file(); took = time.monotonic() - t
wait(lambda: BOXES, 5)
say(took=took, boxes=BOXES, file=json.load(open(path)),
    first=asked("/api/devices/export", 0))
""", TWO + """
ANSWER = {"version": 1, "count": 1, "devices": [{"device_id": "d-1"}]}
SERVERS[1].answers["/api/devices/export"] = lambda r: (time.sleep(.7), ANSWER)[1]
""")
    assert out["file"] == {"version": 1, "count": 1, "devices": [{"device_id": "d-1"}]}
    assert out["took"] < .5 and out["first"] == []
    assert out["boxes"][0][1] == "Export Complete" and "1 device(s)" in out["boxes"][0][2]


def test_an_export_that_fails_leaves_the_old_file():
    out = client("""
path = os.path.join(TMP, "devices.json"); open(path, "w").write("old")
QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (path, ""))
select(0); w.export_devices_to_file(); wait(lambda: BOXES, 5)
say(boxes=BOXES, file=open(path).read())
""", 'SERVERS[0].answers["/api/devices/export"] = 500, {"error": "database is locked"}\n')
    assert out["file"] == "old"
    assert out["boxes"][0][1] == "Export Failed" and "database is locked" in out["boxes"][0][2]


def test_imported_devices_are_shown():
    out = client("""
path = os.path.join(TMP, "devices.json")
json.dump({"devices": [{"device_id": "d-1"}]}, open(path, "w"))
QFileDialog.getOpenFileName = staticmethod(lambda *a, **k: (path, ""))
select(1); w.import_devices_from_file()
ok = wait(lambda: w.devices_tab.devices_table.rowCount() == 1, 5)
say(ok=ok, boxes=BOXES, rows=rows(w.devices_tab.devices_table),
    first=asked("/api/devices/import", 0))
""", TWO + """
def imported(_request):
    SERVERS[1].answers["/api/device/database/devices"] = {"count": 1, "devices": [
        {"device_id": "d-1", "device_name": "device1", "interface": "ens1f0np0",
         "ipv4_address": "192.0.2.5", "status": "Stopped"}]}
    return {"imported": 1, "failed": 0}
SERVERS[1].answers["/api/devices/import"] = imported
""")
    assert out["ok"] and "device1" in str(out["rows"]) and out["first"] == []
    assert out["boxes"][-1][1] == "Import Complete"


def test_an_import_says_in_words_what_did_not_work():
    out = client("""
path = os.path.join(TMP, "devices.json")
QFileDialog.getOpenFileName = staticmethod(lambda *a, **k: (path, ""))
select(1); said = {}
def add(name, text):
    del BOXES[:]; open(path, "w").write(text if isinstance(text, str) else json.dumps(text))
    w.import_devices_from_file()
    wait(lambda: any("Import" in b[1] and b[0] != "question" for b in BOXES), 5)
    said[name] = [b[2].replace(path, "FILE") for b in BOXES]
for name, text in dict(text="hello", number={"devices": 5}, none={"devices": []}, export=[1],
                       session={"streams": {}, "devices": {"r1": {}}}, partly={"devices": [1, 2]}).items():
    add(name, text)
SERVERS[1].answers["/api/devices/import"] = 400, {"error": "devices must be a list"}
add("refused", {"devices": [1]})
say(**said)
""", TWO + """
SERVERS[1].answers["/api/devices/import"] = {"imported": 1, "failed": 1, "errors": [
    "r1: HTTP 409 the port is in use"]}
""")
    no_export = "FILE\nis no file of File > Export Devices."
    assert out["text"] == out["number"] == out["export"] == [no_export]
    assert out["session"][0].startswith(no_export) and "Load Session From" in out["session"][0]
    assert out["none"] == ["There is no device in\nFILE"]
    assert out["partly"][0].startswith("Import 2 devices from\nFILE\nto http")
    assert out["partly"][1] == ("1 of 2 devices imported.\n\nNot imported, or with a warning:\n"
                                "• r1: the port is in use")
    assert out["refused"][1].endswith("did not import the devices: devices must be a list")


# ── Edit > Copy and Paste ───────────────────────────────────────────

def test_copy_and_paste_act_on_the_tab_that_is_open():
    out = client("""
done = []
for name in ("copy_selected_stream", "paste_stream_to_interface"):
    setattr(w, name, lambda name=name: done.append(name))
for name in ("copy_selected_device", "paste_device_to_interface"):
    setattr(w.devices_tab, name, lambda name=name: done.append(name))
out = {}
for name in ("Streams", "Devices", "Topology"):
    tab(name); del done[:]
    entry("Copy").trigger(); entry("Paste").trigger()
    out[name] = list(done)
keys = [entry("Copy").shortcut() == QKeySequence(QKeySequence.Copy),
        entry("Paste").shortcut() == QKeySequence(QKeySequence.Paste)]
say(out=out, keys=keys, bar=w.statusBar().currentMessage())
""", """
import traffic_client.main as main
for name in ("copy_selected_stream", "paste_stream_to_interface"):
    # Bound when the menu is made, so through the object of the window.
    setattr(main.TrafficGeneratorClient, name,
            lambda self, *_a, name=name: self.__dict__[name]())
""")
    assert out["out"] == {
        "Streams": ["copy_selected_stream", "paste_stream_to_interface"],
        "Devices": ["copy_selected_device", "paste_device_to_interface"],
        "Topology": []}
    assert out["keys"] == [True, True] and "Streams and Devices" in out["bar"]


# ── RFC 2544 ────────────────────────────────────────────────────────

RFC = """
from widgets.rfc2544_dialog import Rfc2544Dialog
SEEN = []
def seen(d):
    SEEN.append([d.server_url, d.windowTitle(), d.tx_iface_field.text()])
    if len(SEEN) == 1:
        d.tx_iface_field.setText("used0")
    d.close()
Rfc2544Dialog.exec_ = seen
"""


def test_rfc_2544_runs_on_the_selected_server_and_port():
    out = client("""
select(1, 1); w.show_rfc2544_dialog()
select(1); w.show_rfc2544_dialog()
w.server_tree.clearSelection(); w.server_tree.setCurrentItem(None); w.show_rfc2544_dialog()
select(1); w.server_interfaces[1]["online"] = False; w.show_rfc2544_dialog()
say(seen=SEEN, urls=[s.url for s in SERVERS], boxes=BOXES)
""", TWO + RFC)
    first, second = out["urls"]
    assert [s[0] for s in out["seen"]] == [second, second, first]
    assert all(url in title for url, title, _port in out["seen"])
    # The selected port, the last one of this server, none for another server.
    assert [s[2] for s in out["seen"]] == ["enp160s0f0np0", "used0", ""]
    (kind, title, text), = out["boxes"]
    assert "offline" in text


def test_rfc_2544_does_not_start_without_a_port():
    out = client("""
d = Rfc2544Dialog(w, server_url=SERVERS[0].url); d._on_start(); pump(.3)
say(boxes=BOXES, asked=asked("/api/rfc2544/start"))
""", RFC)
    assert "TX interface" in out["boxes"][0][2] and out["asked"] == []


# ── windows that are closed while they ask the server ───────────────

@pytest.mark.parametrize("what, path", [
    ("show_dpdk_make_ready_dialog", "/api/dpdk/status"),
    ("show_dpdk_diagnostics", "/api/dpdk/verify"),
])
def test_closing_a_dpdk_window_early_does_not_end_the_client(what, path):
    out = client(f"""
import gc
select(0)
QTimer.singleShot(300, lambda: app.activeModalWidget().reject())
w.{what}(); gc.collect()
wait(lambda: asked("{path}")); pump(1.5); gc.collect()
say(alive=True, boxes=BOXES)
""", f"""
def late(_request):
    time.sleep(1); return {{"dpdk_installed": True}}
SERVERS[0].answers.update({{"/api/dpdk/status": late, "/api/dpdk/verify": late}})
""")
    assert out["alive"] and out["boxes"] == []


def test_a_refused_reboot_is_told_after_the_window_is_closed():
    out = client("""
import gc
def reboot():
    d = app.activeModalWidget(); d._trigger_reboot(); d.reject()
select(0); QTimer.singleShot(300, reboot)
w.show_dpdk_make_ready_dialog(); gc.collect()
wait(lambda: BOXES, 4)
say(boxes=BOXES)
""", """
def refused(_request):
    time.sleep(.6); return 403, {"error": "this needs the role admin"}
SERVERS[0].answers.update({"/api/dpdk/status": {"dpdk_installed": True},
                           "/api/system/reboot": refused})
""")
    (kind, title, text), = out["boxes"]
    assert title == "Reboot Request Failed" and "this needs the role admin" in text
