"""Capture → All Captures…: the captures of all servers in one window."""
import os

import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402
from tests.test_ui_menus_actions import TWO  # noqa: E402

SERVER = """
import types
def serve(server, clock=0):
    rows, bodies = [], []
    def start(request):
        body = request.body; bodies.append(body)
        if "(" in body.get("filter", ""):
            return 400, {"error": "can't parse filter expression: syntax error"}
        path = f"/data/captures/{body['interface']}_{len(bodies)}.pcap"
        rows.insert(0, dict(filepath=path, port=body["interface"], filter=body.get("filter", ""), running=True,
            began=time.time() - clock - 65, until=None, packets=1500, dropped=0, size=1_234_567, ended="",
            limits={"packets": body["max_packets"]} if body.get("max_packets") else {}))
        return {"message": "Capture started", "filepath": path}
    def stop(request):
        row = [r for r in rows if r["running"] and r["port"] == request.body["interface"]][0]
        row.update(running=False, until=time.time() - clock)
        return {"message": "Capture stopped", **{k: row[k] for k in ("filepath", "packets", "dropped", "ended")}}
    def delete(request):
        rows[:] = [r for r in rows if r["filepath"] not in request.body["filepaths"]]; return {"deleted": 1}
    server.answers.update({"/api/capture/list": lambda r: {"captures": rows, "free": 12e9, "now": time.time() - clock},
        "/api/capture/start": start, "/api/capture/stop": stop, "/api/capture/delete": delete,
        "/api/capture/download": {"it": "is the file"}})
    return types.SimpleNamespace(rows=rows, bodies=bodies)
SAVE_AS = [""]
QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (SAVE_AS[0], ""))
QFileDialog.getExistingDirectory = staticmethod(lambda *a, **k: TMP)
"""
WINDOW = """
def shown():
    return [[c.table.item(r, k).text() for k in range(c.table.columnCount())] for r in range(c.table.rowCount())]
def idle():
    pump(.05); return wait(lambda: not c._busy and not c._asking, 8)
def fresh():
    idle(); c.refresh(); idle()
def pick(*rows):
    c.table.clearSelection()
    for r in rows: c._select(r)
    return [n for n, b in c.buttons.items() if b.isEnabled()]
w.captures_action.trigger(); c = w._captures_window; idle()
"""


def client(code, before):
    return run_client(WINDOW + code, before=SERVER + before)


def test_start_on_several_ports_and_stop():
    out = client("""
empty = shown(), c._empty._label.text()
c.ports.setText("TG 0 - ens1f0np0, TG 1 - ens1f0np0"); c.filter.setText("udp port 4791"); c.packets.setValue(5000)
c.beginning.setValue(128); c.start_button.click(); busy = c.start_button.isEnabled(); idle(); fresh()
rows = shown(); can = pick(0, 1); c.buttons["Stop"].click(); fresh(); kept = len(c.selected())
say(empty=empty, busy=busy, rows=rows, can=can, bodies=A.bodies + B.bodies, after=[r[2] for r in shown()],
    kept=kept, then=pick(0), status=c.status.text(), boxes=BOXES)
""", TWO + "A = serve(SERVERS[0]); B = serve(SERVERS[1], clock=7200)\n")
    assert out["empty"][0] == [] and out["empty"][1].startswith("No captures yet")
    assert out["busy"] is False and out["boxes"] == []
    assert out["bodies"] == [{"interface": "ens1f0np0", "filter": "udp port 4791", "max_packets": 5000,
                              "max_bytes_of_each": 128}] * 2
    for row in out["rows"]:
        assert row[1:6] == ["ens1f0np0", "Capturing, at most 5,000 packets", "1,500", "0", "1.2 MB"]
        assert row[7].startswith("1 min ") and row[8] == "udp port 4791"
    assert abs(int(out["rows"][0][6][:2]) - int(out["rows"][1][6][:2])) in (0, 1, 23), "one clock is 2 h behind"
    assert out["can"] == ["Stop"] and out["then"] == ["Save", "Replay", "Delete"]
    assert out["after"] == ["Stopped", "Stopped"] and out["kept"] == 2
    assert out["status"].count("12.0 GB free") == 2


def test_the_reason_for_each_port_that_did_not_start():
    out = client("""
c.ports.setText(""); c.start_button.click(); none = list(BOXES); del BOXES[:]
c.ports.setText("TG 0 - ens1f0np0, TG 1 - ens1f0np0"); c.filter.setText("udp ("); c.start_button.click(); idle()
say(none=none, boxes=BOXES, status=c.status.text(), started=asked_start())
""", TWO + """
A = serve(SERVERS[0])
asked_start = lambda: [a[1] for a in SERVERS[1].asked if "start" in a[1]]
""")
    assert out["none"][0][2] == "Choose the ports to capture."
    (box,) = out["boxes"]
    first, second = box[2].split("\n")
    assert first == "TG 0 - ens1f0np0: can't parse filter expression: syntax error."
    assert second.startswith("TG 1 - ens1f0np0: its server runs an older netgen. Upgrade it")
    assert out["started"] == [], "it would capture everything"
    assert "TG 1 runs an older netgen" in out["status"]


def test_save_replay_and_delete():
    out = client("""
for port in ("ens1f0np0", "enp160s0f0np0"):
    c.ports.setText("TG 0 - " + port); c.start_button.click(); idle()
fresh(); pick(0, 1); c.buttons["Stop"].click(); fresh()
open(os.path.join(TMP, "TG0_ens1f0np0_1.pcap"), "w").write("mine")
pick(0, 1); c.buttons["Save"].click(); idle(); fresh(); saved = c.status.text(); files = {f: open(os.path.join(TMP, f)).read() for f in sorted(os.listdir(TMP)) if ".pcap" in f}
pick(0); c.buttons["Replay"].click(); cancelled = c._busy
SAVE_AS[0] = os.path.join(TMP, "again.pcap"); seen = []
def look(d):
    seen.append([d.enable_pcap_checkbox.isChecked(), d.pcap_file_path.text(), d.stream_name.text(), d.tabs.tabText(d.tabs.currentIndex())]); return 0
from widgets.stream_dialog import AddStreamDialog
AddStreamDialog.exec = look
c.buttons["Replay"].click(); wait(lambda: seen, 5)
ANSWER[0] = QMessageBox.No; pick(1); c.buttons["Delete"].click(); idle(); no = len(A.rows)
ANSWER[0] = QMessageBox.Yes; c.buttons["Delete"].click(); fresh()
say(files=files, saved=saved, cancelled=cancelled, seen=seen, no=no, left=[r["port"] for r in A.rows], shown=shown(), boxes=BOXES)
""", """
A = serve(SERVERS[0]); ANSWER = [0]
QMessageBox.question = staticmethod(lambda _w, title, text, *a: BOXES.append(("question", title, text)) or ANSWER[0])
""")
    assert out["files"] == {"TG0_ens1f0np0_1.pcap": "mine", "TG0_ens1f0np0_1 (2).pcap": '{"it": "is the file"}',
                            "TG0_enp160s0f0np0_2.pcap": '{"it": "is the file"}'}
    assert out["saved"].startswith("Saved 2 files in ") and out["cancelled"] is False
    (seen,) = out["seen"]
    assert seen[0] and seen[1].endswith("again.pcap") and seen[2:] == ["again", "PCAP Replay"]
    assert out["no"] == 2 and out["left"] == ["enp160s0f0np0"] and len(out["shown"]) == 1
    assert "can't be undone" in out["boxes"][-1][2]


def test_lost_packets_empty_captures_and_servers_that_are_gone():
    out = client("""
A.rows.append(dict(filepath="/data/captures/a.pcap", port="a", filter="", running=False, began=None, until=time.time() - 90000,
    packets=None, dropped=None, size=24, ended="", limits={}))
c.ports.setText("TG 0 - ens1f0np0"); c.start_button.click(); idle(); A.rows[0].update(packets=0, dropped=25000); fresh()
rows, tip = shown(), c.table.item(0, 4).toolTip()
pick(0); c.buttons["Stop"].click(); fresh(); boxes = list(BOXES)
SERVERS[0].answers["/api/capture/list"] = 500, {"error": "no room"}; fresh(); wrong = c.status.text(), len(shown())
w.server_interfaces[0]["online"] = False; fresh(); offline = c.status.text()
c.close(); from PyQt5 import sip; from PyQt5.QtCore import QEvent; app.sendPostedEvents(None, QEvent.DeferredDelete); gone = sip.isdeleted(c); w.captures_action.trigger(); again = w._captures_window.isVisible()
say(rows=rows, tip=tip, boxes=boxes, wrong=wrong, offline=offline, gone=gone, again=again)
""", "A = serve(SERVERS[0])\n")
    first, second = out["rows"]
    assert first[4] == "25,000" and "could not write them" in out["tip"]
    assert second[2:6] == ["Stopped", "—", "—", "24 bytes"] and "-" in second[6] and second[7] == "—"
    assert out["boxes"][0][1] == "Nothing Captured"
    assert "no room" in out["wrong"][0] and out["wrong"][1] == 0
    assert out["offline"] == "TG 0 is offline"
    assert out["gone"] and out["again"]


def test_a_file_that_does_not_arrive_whole(tmp_path, monkeypatch):
    import capture_client

    class Answer:
        status_code, headers = 200, {"Content-Length": "10"}
        __enter__, __exit__ = lambda self: self, lambda self, *_: False

        def iter_content(self, chunk_size):
            yield b"12345"
    monkeypatch.setattr(capture_client.requests, "get", lambda *a, **k: Answer())
    path, told = tmp_path / "a.pcap", []
    path.write_text("the old one")
    client = capture_client.PacketCaptureClient("http://192.0.2.1:5050")
    assert "before the file was complete" in client.download_capture("/x.pcap", str(path), told.append)["error"]
    assert path.read_text() == "the old one" and os.listdir(tmp_path) == ["a.pcap"] and told == [50]
