"""Edit of a running stream: what the user can do until the server has stopped it."""
import pytest

pytest.importorskip("PyQt5")
from tests.ui_stream_ports import run  # noqa: E402

SESSION = """
STREAMS["TG 0 - Port: ens1f0np0"] = [stream("s1", "web_1", "TG 0 - Port: ens2f0np0")]; write_session()
def slow(request): time.sleep(.6); return {"stopped": []}
SERVERS[0].answers["/api/traffic/stop"] = slow
SERVERS[0].answers["/api/streams/stats"] = lambda request: {"active_streams": [
    {"stream_id": "s1", "stream_name": "web_1", "interface": "ens1f0np0", "status": "running",
     "tx_count": 1000, "rx_count": 1000}]}
"""
EDIT = """
select("s1"); w.start_stream(); pump(.2); LOG.clear(); BOXES.clear(); seen = []
def meanwhile(do):
    \"\"\"do() as soon as the server was asked to stop the stream\"\"\"
    if asked("stop"): return do()
    QTimer.singleShot(15, lambda: meanwhile(do))
def move(d): d.port_input.setText("TG 0 - ens1f1np1"); d.frame_size.setText("555")
"""


@pytest.mark.parametrize("answer, change, sent", [
    ("Move and start", "move", ["stop", "start"]),
    ("Restart", "lambda d: d.frame_size.setText('555')", ["stop", "start"])])
def test_the_window_waits_until_the_stream_is_stopped(answer, change, sent):
    """Another edit, Delete or Stop was possible, and one of the two got lost."""
    out = run(EDIT + f"""
ANSWERS.append("{answer}")
def look():
    d = app.activeModalWidget(); QTest.keyClick(d, Qt.Key_Escape); d.close(); pump(.05)
    seen.extend([[l.text() for l in d.findChildren(QLabel)], d.isVisible(), app.activeModalWidget() is d])
meanwhile(look); edit("s1", {change}); pump(.3)
say(seen=seen, after=app.activeModalWidget(), sent=[what for _, what, _ in asked("stop", "start")],
    size=[s["protocol_selection"]["frame_size"] for s in everything()], boxes=BOXES)
""", SESSION)
    assert out["seen"] == [["Stopping web_1 on TG 0 - ens1f0np0 ..."], True, True]
    assert out["after"] is None and out["sent"] == sent
    assert out["size"] == ["555"] and out["boxes"] == []


@pytest.mark.parametrize("do, what", [
    ("w.streams.clear()", "deleted"),
    ("w.streams.update({key: [dict(l[0])] for key, l in w.streams.items()})", "changed")])
def test_a_stream_that_is_not_the_same_any_more(do, what):
    """It said 'Failed to edit the stream: ' without a reason."""
    out = run(EDIT + f"""
ANSWERS.append("Move and start"); meanwhile(lambda: {do})
edit("s1", move); pump(.3)
say(boxes=BOXES, sent=[what for _, what, _ in asked("stop", "start")], ports=[key for key, l in w.streams.items() if l])
""", SESSION)
    assert out["boxes"] == [["warning", "Stream Not Saved",
                             f"web_1 was {what} in the meantime. This edit was not saved."]]
    assert out["sent"] == ["stop"]
    assert out["ports"] == ([] if what == "deleted" else ["TG 0 - Port: ens1f0np0"])
