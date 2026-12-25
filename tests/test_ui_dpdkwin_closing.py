"""A flow of a Blast a Flow window has no row in the stream table. Stop All ends
it all the same, and so does closing the client: it went on at line rate."""
import pytest

pytest.importorskip("PyQt5")
from tests.test_ui_dpdkwin_blast import client  # noqa: E402


def test_closing_the_window_tells_when_the_flow_can_not_be_stopped():
    out = client("""
d = blast(); d.begin(); button(d, "Stop Flow")
A["/api/traffic/stop"] = (500, {"error": "database is locked"})
d.reject()
def boxes():
    return [b for b in app.topLevelWidgets() if isinstance(b, QMessageBox) and b.isVisible()]
wait(boxes); box, = boxes()
say(tries=len(sent("/api/traffic/stop")), text=box.text(), more=box.informativeText(),
    modal=box.isModal(), url=SERVERS[0].url, running=w._any_stream_running())
A["/api/traffic/stop"] = stop
next(b for b in box.buttons() if b.text() == "Stop It Now").click()
say(gone=wait(lambda: not RUNS)); pump(.3)
say(later=w._any_stream_running(), boxes=len(boxes()))
""")
    assert out["tries"] == 2 and not out["modal"]
    host = out["url"].split("//")[1]
    assert out["text"] == f"The flow on ens1f0np0 of {host} still runs."
    assert "database is locked" in out["more"]
    assert out["running"] and out["gone"]
    assert not out["later"] and out["boxes"] == 0


def test_stop_all_stops_the_flow_of_a_window():
    out = client("""
tip = w.all_streams_toggle_btn.toolTip
say(before=tip())
d = blast(); d.begin(); button(d, "Stop Flow")
flow = next(iter(RUNS)); say(during=tip())
w._toggle_all_streams()
say(gone=wait(lambda: not RUNS), button=button(d, "Start Flow Again"),
    asked=sent("/api/traffic/stop"), flow=flow, boxes=BOXES, after=tip())
""")
    assert out["gone"] and out["button"] and out["boxes"] == []
    (body,), = [out["asked"]]
    assert [s["stream_id"] for s in body["streams"]] == [out["flow"]]
    assert "Start" in out["before"] and "Stop ALL" in out["during"]
    assert "Start" in out["after"]


QUIT = """
quits = []
w._schedule_force_quit = lambda *_: quits.append(1)
w._ask_about_unsaved = lambda: quits.append("unsaved") or True
d = blast(); d.begin(); button(d, "Stop Flow"); flow = next(iter(RUNS))
"""


def test_the_flow_ends_before_the_client_does():
    out = client(QUIT + """
SLOW = stop
def slow(r):
    time.sleep(.7); return SLOW(r)
A["/api/traffic/stop"] = slow
w.close(); say(waits=w.isVisible() and len(quits))
wait(lambda: 1 in quits)
say(ids=[s["stream_id"] for b in sent("/api/traffic/stop") for s in b["streams"]],
    flow=flow, runs=len(RUNS), quits=quits, asked=ASKED)
""")
    assert out["waits"] == 1                    # only the first question so far
    assert out["ids"] == [out["flow"]] and out["runs"] == 0
    assert out["quits"] == ["unsaved", 1]       # that is not asked twice
    assert out["asked"] == []


def test_quitting_asks_when_the_flow_can_not_be_stopped():
    out = client(QUIT + """
A["/api/traffic/stop"] = (500, {"error": "database is locked"})
w.close(); wait(lambda: ASKED)
say(stays=1 not in quits, asked=list(ASKED))
CLICKS.append("Quit Anyway"); w.close()
say(quits=wait(lambda: 1 in quits), questions=len(ASKED), unsaved=quits.count("unsaved"))
""")
    (text, more, default), = out["asked"]
    assert out["stays"] and default == "Don't Quit"
    assert "ens1f0np0" in text and "still runs" in text
    assert "database is locked" in more
    assert out["quits"] and out["questions"] == 2
    assert out["unsaved"] == 2                  # the user stayed in between
