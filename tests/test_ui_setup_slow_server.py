"""Windows of the client when a server is slow: they ask it in a thread, say
what is going on, and tell the result, also when they are closed by then."""
import json

import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402

BEFORE = """
A = SERVERS[0].answers
def late(answer, seconds=.6):
    def f(_request):
        time.sleep(seconds)
        return answer
    return f
"""
START = """
def asked(path):
    return [a[2] for a in SERVERS[0].asked if a[1] == path]
"""


def client(code, before=""):
    return run_client(START + code + """
say(boxes=BOXES, waited=IN_WINDOW, url=SERVERS[0].url)
""", before=BEFORE + before)


# ── Setup RDMA follows the log ──────────────────────────────────────

RDMA = """
from widgets.setup_rdma_dialog import SetupRdmaDialog
d = SetupRdmaDialog(SERVERS[0].url, parent=w); d.show()
wait(lambda: d.install_btn.isEnabled())
d.install_btn.click(); IN_WINDOW.clear()
wait(lambda: d._poll_timer is not None); d._poll_timer.setInterval(100)
"""
LOG = "/api/admin/install_rdma/log"


def test_the_rdma_log_is_asked_for_in_a_thread_one_at_a_time():
    out = client(RDMA + f"""
wait(lambda: "line 3" in d.log_view.toPlainText())
say(most=MOST[0], log=d.log_view.toPlainText(), status=d.status_label.text())
RUNNING[0] = False
wait(lambda: d.install_btn.isEnabled()); done = len(asked("{LOG}")); pump(.5)
say(end=d.status_label.text(), more=len(asked("{LOG}")) - done)
""", f"""
NOW, MOST, RUNNING = [0], [0], [True]
def log(_request):
    NOW[0] += 1; MOST[0] = max(MOST[0], NOW[0])
    time.sleep(.3)
    NOW[0] -= 1
    n = len([a for a in SERVERS[0].asked if a[1] == "{LOG}"])
    return {{"running": RUNNING[0], "return_code": 0,
            "log": "".join(f"line {{i}}\\\\n" for i in range(n))}}
A.update({{"/api/admin/install_rdma": {{"started": True, "pid": 7}}, "{LOG}": log}})
""")
    assert out["waited"] == [] and out["most"] == 1
    assert "pid 7" in out["status"]
    assert "install complete" in out["end"] and out["more"] == 0


def test_the_rdma_window_says_when_no_log_comes():
    out = client(RDMA + f"""
wait(lambda: "No log" in d.status_label.text())
say(lost=d.status_label.text(), tries=len(asked("{LOG}")), install=d.install_btn.isEnabled())
A["{LOG}"] = {{"running": True, "log": "still here"}}
wait(lambda: "No log" not in d.status_label.text())
say(back=d.status_label.text())
""", f"""
A.update({{"/api/admin/install_rdma": {{"started": True, "pid": 7}},
          "{LOG}": (503, {{"error": "the server is busy"}})}})
""")
    assert out["tries"] >= 3        # one that is lost is no news
    assert "the server is busy" in out["lost"] and "127.0.0.1" in out["lost"]
    assert not out["install"], "the install still runs on the server"
    assert "pid 7" in out["back"]


@pytest.mark.parametrize("answer", [
    (500, {"error": "the disk of the server is broken " * 20}),
    (403, {"error": "this needs another role " * 40, "code": "role"}),
])
def test_the_rdma_window_keeps_its_width(answer):
    """It grew with the text of the server, out of the screen."""
    out = client("""
w.resize(1280, 720); pump(.2)
""" + RDMA + """
before = d.width()
wait(lambda: "No log" in d.status_label.text()); pump(.3)
label = d.status_label
say(before=before, after=d.width(), least=d.minimumSizeHint().width(),
    text=label.text(), seen=label.height() >= label.heightForWidth(label.width()))
""", f"""
_f = app.font(); _f.setPointSize(13); app.setFont(_f)
A.update({{"/api/admin/install_rdma": {{"started": True, "pid": 7}}, "{LOG}": {answer!r}}})
""")
    assert out["after"] == out["before"] and out["least"] <= out["before"]
    assert answer[1]["error"][:150] in out["text"] and out["seen"]
    assert "…" in out["text"]       # not the whole output of a program
    assert out["text"].endswith("Asking again...")


# ── EVPN Inject ─────────────────────────────────────────────────────

EVPN = """
from widgets.evpn_inject_dialog import EvpnInjectDialog
IN_WINDOW.clear(); SERVERS[0].asked.clear()
d = EvpnInjectDialog(w, server_url=SERVERS[0].url, default_iface="vxlan100")
d.show()
def on():
    return [b.isEnabled() for b in (d.inject_btn, d.inject_btn_t5, d.refresh_btn, d.active_table)]
"""
INJECTIONS = """
LIST = "/api/evpn/type2/list"
A[LIST] = late({"injections": [{"inject_id": "abcdefgh-1", "iface": "vxlan100", "count": 5}]})
"""


def test_evpn_inject_and_clear():
    out = client(EVPN + """
pump(.2); say(reading=d.list_label.text(), off=on())
wait(lambda: d.active_table.rowCount() == 1)
say(read=d.list_label.text(), on=on())
d.inject_btn.click(); pump(.2)
say(injecting=d.status_label.text(), off2=on())
wait(lambda: "OK" in d.status_label.text())
wait(lambda: len(asked(LIST)) == 2 and all(on()))
say(injected=d.status_label.text())
d.active_table.cellWidget(0, d.COL_CLEAR).click(); pump(.2)
say(clearing=d.status_label.text(), off3=on())
wait(lambda: "Cleared" in d.status_label.text())
wait(lambda: len(asked(LIST)) == 3 and all(on()))
say(lists=len(asked(LIST)), sent=asked("/api/evpn/type2/clear"),
    injects=len(asked("/api/evpn/type2/inject")))
""", INJECTIONS + """
A["/api/evpn/type2/inject"] = late({"ok_count": 50, "failed_count": 0, "count": 50})
A["/api/evpn/type2/clear"] = late({"ok_count": 50, "failed_count": 0})
""")
    assert out["waited"] == []
    assert out["reading"] == "Reading the list..." and out["read"] == ""
    assert out["off"] == out["off2"] == out["off3"] == [False] * 4
    assert out["on"] == [True] * 4
    assert out["injecting"].startswith("Injecting") and "127.0.0.1" in out["injecting"]
    assert "50 kernel command(s) OK" in out["injected"]
    assert out["clearing"].startswith("Clearing inject abcdefgh")
    assert out["sent"] == [{"inject_id": "abcdefgh-1"}] and out["injects"] == 1


def test_evpn_says_why_there_is_no_list():
    out = client(EVPN + """
wait(lambda: "Not read" in d.list_label.text())
say(why=d.list_label.text(), on=on())
""", 'A["/api/evpn/type2/list"] = late((403, {"error": "this needs a login"}))')
    assert "this needs a login" in out["why"] and out["on"] == [True] * 4


@pytest.mark.parametrize("answer, boxes", [
    ((409, {"error": "These routes would cover the router"}), 1),
    ({"ok_count": 5, "failed_count": 0, "count": 5}, 0),
])
def test_evpn_tells_a_refusal_after_closing(answer, boxes):
    out = client(EVPN + """
wait(lambda: all(on()))
d.inject_btn.click(); d.reject(); lists = len(asked(LIST))
del d
wait(lambda: asked("/api/evpn/type2/inject")); pump(1.2)
say(more=len(asked(LIST)) - lists)
""", INJECTIONS + f'A["/api/evpn/type2/inject"] = late({answer!r})')
    assert out["more"] == 0     # nobody looks at the list any more
    assert len(out["boxes"]) == boxes
    if boxes:
        assert "would cover the router" in out["boxes"][0][2]


# ── Orphan workers ──────────────────────────────────────────────────

REAP = """
from widgets.orphan_chip import OrphanReapDialog
IN_WINDOW.clear()
d = OrphanReapDialog({SERVERS[0].url: [{"pid": 4242}], "http://192.0.2.9": []}, w)
d.show()
def buttons():
    return {b.text(): b.isEnabled() for b in d.findChildren(QPushButton)}
say(first=buttons())
d._reap_btn.click(); pump(.2)
say(says=d._status.text(), then=buttons())
"""


def test_reap_all():
    out = client(REAP + """
wait(lambda: not d.isVisible())
say(result=d.result(), sent=asked("/api/streams/orphans/reap"))
""", 'A["/api/streams/orphans/reap"] = late({"terminated": [4242], "failed": []})')
    assert out["waited"] == [] and out["boxes"] == []
    assert out["says"] == f"Reaping on {out['url']}..."
    assert out["first"] == {"🧹 Reap all": True, "Cancel": True}
    # Nothing can be cancelled any more, only the window can go.
    assert out["then"] == {"🧹 Reap all": False, "Close": True}
    assert out["result"] == 1 and out["sent"] == [{"pids": [4242]}]


@pytest.mark.parametrize("close", ["", "d.reject(); del d"])
def test_reap_all_refused(close):
    out = client(REAP + close + """
wait(lambda: BOXES)
""", 'A["/api/streams/orphans/reap"] = late((403, {"error": "this needs the role admin"}))')
    (_kind, title, text), = out["boxes"]
    assert title == "Some reaps failed" and "this needs the role admin" in text


# ── Add TGEN Chassis: restart and reboot ────────────────────────────

TGEN = """
import widgets.add_tgen_dialog as tgen
host, number = SERVERS[0].url.split("//")[1].split(":")
tgen._load_history = lambda: [{"address": host, "port": int(number), "scheme": "http"}]
QMessageBox.warning = staticmethod(lambda parent, title, text, *a, **k: (
    BOXES.append(("warning", title, text)), QMessageBox.Yes)[1])
d = tgen.AddTGenDialog(w); d.show()
gone = []; d.server_rebooted.connect(gone.append)
wait(lambda: not d._worker.isRunning()); pump(.2)
d.table.selectRow(0); IN_WINDOW.clear(); BOXES.clear()
"""


@pytest.mark.parametrize("button, path, answer, said, gone", [
    ("restart_btn", "/api/system/restart_service", {"ok": True}, "Restart scheduled", 0),
    ("restart_btn", "/api/system/restart_service", (404, {}), "pre-v0.5.3", 0),
    ("restart_btn", "/api/system/restart_service",
     (409, {"error": "an install runs"}), "an install runs", 0),
    ("reboot_btn", "/api/system/reboot", {"ok": True}, "Reboot scheduled", 1),
    ("reboot_btn", "/api/system/reboot", (404, {}), "pre-v0.5.2", 0),
    ("reboot_btn", "/api/system/reboot", (403, {"error": "role admin"}), "role admin", 0),
])
def test_restart_and_reboot(button, path, answer, said, gone):
    out = client(TGEN + f"""
d.{button}.click(); pump(.2)
say(asks=d.status_lbl.text(), on=[d.restart_btn.isEnabled(), d.reboot_btn.isEnabled()])
wait(lambda: d.reboot_btn.isEnabled())
say(said=d.status_lbl.text(), gone=gone, sent=asked("{path}"),
    again=d.restart_btn.isEnabled())
""", f'A["{path}"] = late({answer!r})')
    assert out["waited"] == [] and len(out["boxes"]) == 1       # the question
    assert out["asks"].startswith("Asking 127.0.0.1") and out["on"] == [False, False]
    assert said in out["said"] and out["again"]
    assert len(out["gone"]) == gone and len(out["sent"]) == 1


@pytest.mark.parametrize("answer, boxes, gone", [
    ({"ok": True}, 1, 1), ((403, {"error": "role admin"}), 2, 0)])
def test_a_reboot_is_told_after_closing(answer, boxes, gone):
    out = client(TGEN + """
d.reboot_btn.click(); d.reject(); del d
wait(lambda: asked("/api/system/reboot")); pump(1)
say(gone=gone)
""", f'A["/api/system/reboot"] = late({answer!r})')
    assert len(out["boxes"]) == boxes and len(out["gone"]) == gone
    if boxes == 2:
        assert "role admin" in out["boxes"][1][2]


def test_closing_the_chassis_window_waits_for_nothing():
    out = client(TGEN + """
d._start_reachability_probe(); pump(.1)
since = time.monotonic(); d.close(); say(took=time.monotonic() - since)
pump(1.5)
""", 'A["/api/admin/health"] = late({}, 1)')
    assert out["took"] < .5


# ── the start with a server on the command line ─────────────────────

def test_start_with_a_slow_server():
    out = client("""
wait(lambda: SERVER().get("online"))
top = w.server_tree.topLevelItem(0)
wait(lambda: w.server_tree.topLevelItem(0).childCount() == 2); pump(.3)
say(took=TOOK[0], ports=w.server_tree.topLevelItem(0).childCount(),
    online=SERVER().get("online"), known=len(SERVER()["interfaces"]),
    offer=w.make_server_online_action.isEnabled())
""", """
A["/api/ping"] = late({"status": "ok"}, 1); A["/api/interfaces"] = late(A["/api/interfaces"], 1)
SERVER = lambda: w.server_interfaces[0]
TOOK = []
class TrafficGeneratorClient(TrafficGeneratorClient):
    def __init__(self, *a, **k):
        since = time.monotonic()
        super().__init__(*a, **k)
        TOOK.append(time.monotonic() - since)
""")
    assert out["waited"] == [] and out["took"] < 1
    assert out["online"] and out["ports"] == out["known"] == 2
    assert not out["offer"], "no server is offline"


def test_start_without_its_server():
    out = client("""
pump(1)
say(online=w.server_interfaces[0]["online"], servers=w.server_tree.topLevelItemCount(),
    offer=w.make_server_online_action.isEnabled())
""", """
A["/api/interfaces"] = (500, {"error": "broken"})
wait_, wait = wait, lambda cond, seconds=8: wait_(cond, min(seconds, 1.5))
""")
    assert out["waited"] == [] and out["boxes"] == []
    assert out["online"] is False and out["servers"] == 1
    assert out["offer"], "the menu entry to try it again"


# ── Clear All Devices asks for the number first ─────────────────────

@pytest.mark.parametrize("answer, said", [
    ({"count": 7, "devices": []}, "<b>7</b> device(s)"),
    ((500, {"error": "no"}), "<b>every</b> device"),
])
def test_clear_all_devices(answer, said):
    out = client("""
TEXTS = []
QInputDialog.getText = staticmethod(lambda parent, title, text: (
    TEXTS.append(text), ("CLEAR", True))[1])
IN_WINDOW.clear()
w.clear_all_devices_on_server(); pump(.4)
say(shown=[p.labelText() for p in w.findChildren(QProgressDialog) if p.isVisible()])
wait(lambda: any(b[1] == "Devices cleared" for b in BOXES))
say(texts=TEXTS, sent=len(asked("/api/devices/clear_all")))
""", f"""
A["/api/device/database/devices"] = late({answer!r})
A["/api/devices/clear_all"] = late({{"total": 7, "removed": 7}})
""")
    assert "GET /api/device/database/devices" not in out["waited"]
    assert out["shown"] == [f"Counting the devices on {out['url']}..."]
    text, = out["texts"]
    assert said in text and out["sent"] == 1


# ── a session with devices that were removed ────────────────────────

def test_a_session_does_not_wait_for_the_removal_of_its_old_devices():
    device = {"device_id": "gone-1", "Device Name": "old1", "VLAN": "10",
              "Interface": "TG 0 - ens1f0np0", "IPv4": "10.0.0.1", "Protocols": "BGP"}
    out = client("""
wait(lambda: len(asked("/api/device/remove")) == 2); pump(1)
with open(os.path.join(TMP, "session.json")) as f:
    left = json.load(f)["removed_devices"]
say(left=left, sent=asked("/api/device/remove"), cleaned=asked("/api/device/cleanup"))
""", f"""
with open(os.path.join(TMP, "session.json"), "w") as f:
    json.dump({{"servers": [], "streams": {{}},
               "removed_devices": ["gone-0", "gone-1", "gone-2"],
               "devices": json.loads('''{json.dumps({
                   "old1": device, "old2": dict(device, device_id="gone-2",
                                                **{"Device Name": "old2"})})}''')}}, f)
A["/api/device/cleanup"] = late({{}})
A["/api/device/remove"] = lambda r: (
    (500, {{}}) if r.body["device_id"] == "gone-2" else {{}})
""")
    assert not [w for w in out["waited"] if "/api/device/" in w and "POST" in w]
    assert [d["device_id"] for d in out["sent"]] == ["gone-1", "gone-2"]
    assert out["sent"][0]["interface"] == "ens1f0np0"
    assert out["sent"][0]["protocols"] == ["BGP"]
    assert out["cleaned"][0]["cleanup_only"] is True
    assert out["left"] == []


def test_the_chassis_buttons_need_a_selected_server():
    out = client(TGEN + """
names = "connect_selected_btn", "remove_btn", "restart_btn", "reboot_btn"
def on():
    return [getattr(d, n).isEnabled() for n in names]
say(one=on()); d.table.clearSelection(); say(none=on())
d.table.selectRow(0); d.restart_btn.click(); pump(.1); d.table.clearSelection()
d.table.selectRow(0); say(asking=on()); wait(lambda: on()[2]); say(after=on())
""", 'A["/api/system/restart_service"] = late({"ok": True})')
    assert out["one"] == out["after"] == [True] * 4
    assert out["none"] == [False] * 4
    assert out["asking"] == [True, True, False, False], "one restart at a time"


def test_the_rdma_device_window_shows_both_answers():
    """The later answer wiped out the earlier one, and "Loaded" was there
    before any answer."""
    out = client("""
def texts():
    d, = [d for d in app.topLevelWidgets() if d.windowTitle() == "RDMA Devices" and d.isVisible()]
    head = QTextDocument(); head.setHtml(d.findChildren(QLabel)[0].text())
    return head.toPlainText(), d.findChildren(QTextEdit)[0].toPlainText()
def shown():
    w.server_tree.clearSelection(); w.server_tree.topLevelItem(0).setSelected(True)
    w.show_rdma_devices_dialog(); first = texts(); wait(lambda: "perftest" in texts()[1])
    pump(.8); last = texts()
    for d in app.topLevelWidgets():
        if d.windowTitle() == "RDMA Devices": d.close()
    return first, last
A = SERVERS[0].answers
say(tools_first=shown())
A["/api/rdma/devices"], A["/api/rdma/perftest/installed"] = (
    {"devices": [{"name": "mlx5_0"}]}, late({"installed": True, "version": "24"}))
say(tools_last=shown())
""", """
A["/api/rdma/devices"] = late({"devices": [{"name": "mlx5_0"}]})
A["/api/rdma/perftest/installed"] = {"installed": False}
""")
    first, last = out["tools_first"]
    assert first[0].startswith("Loading") and last[0].startswith("Loaded")
    assert "mlx5_0" in last[1] and "Setup RDMA" in last[1]
    assert "mlx5_0" in out["tools_last"][1][1] and "perftest 24" in out["tools_last"][1][1]
