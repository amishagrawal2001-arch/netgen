"""One edit and Apply restarted all running streams, also those of other
servers. Their counts began at 0 again, and a test that ran was broken off."""
import pytest

pytest.importorskip("PyQt5")
from tests.ui_streams import run  # noqa: E402

RUN = """
def start(*ids):
    for sid in ids:
        T.selectRow(row(sid)); w.start_stream(); pump(.2)
def restarted():
    got = sent("restart")
    for s in SERVERS: s.asked.clear()
    return got
def tip(): return w.apply_stream_button.toolTip()
start("a1", "a2", "b1", "b2")
"""


def test_apply_restarts_only_what_was_edited():
    out = run(RUN + """
say(tip0=tip()); w.apply_stream(); pump(.2); say(none=restarted())
T.item(row("a2"), 8).setText("512"); pump(.1)
T.cellWidget(row("b1"), 15).setCurrentText("Yes"); pump(.1)
say(dirty=sorted(w._dirty_streams()), tip=tip())
w.apply_stream(); pump(.2)
say(two=restarted(), after=sorted(w._dirty_streams()),
    status=[model(s)["status"] for s in ("a1", "a2", "b1", "b2")])
# Enabled off: stopped, and nothing else happens
from PyQt5.QtWidgets import QCheckBox
cell = T.cellWidget(row("b2"), 3)
(cell if isinstance(cell, QCheckBox) else cell.findChild(QCheckBox)).click(); pump(.1)
w.apply_stream(); pump(.2)
say(off=[sent("stop"), restarted()], status2=[model(s)["status"] for s in ("a1", "a2", "b1", "b2")])
""")
    assert "all \\nrunning" in out["tip0"] or "all running" in out["tip0"].replace("\\n", " ")
    assert out["none"] == [[0, ["a1", "a2"]], [1, ["b1", "b2"]]], "as before, for one who wants that"
    assert out["dirty"] == ["a2", "b1"] and "2 unapplied" in out["tip"]
    assert out["two"] == [[0, ["a2"]], [1, ["b1"]]] and out["after"] == []
    assert out["status"] == ["running"] * 4
    assert out["off"] == [[[1, ["b2"]]], []]
    assert out["status2"] == ["running", "running", "running", "stopped"]


def test_a_start_sends_the_edits_too():
    """So the stream is not restarted by the next Apply for another one."""
    out = run(RUN + """
T.selectRow(row("a1")); w.stop_stream(); pump(.2)
T.item(row("a1"), 8).setText("512"); pump(.1); edited = sorted(w._dirty_streams())
start("a1"); say(edited=edited, started=sorted(w._dirty_streams()))
T.item(row("b1"), 8).setText("512"); pump(.1); restarted(); w.apply_stream(); pump(.2)
say(apply=restarted())
# A server that does not take it
T.selectRow(row("a1")); w.stop_stream(); pump(.2); T.item(row("a1"), 8).setText("1024"); pump(.1)
SERVERS[0].answers["/api/traffic/start"] = {"started_streams": [{"stream_id": "a1", "error": "no"}]}
start("a1"); say(refused=sorted(w._dirty_streams()))
""")
    assert out["edited"] == ["a1"] and out["started"] == []
    assert out["apply"] == [[1, ["b1"]]]
    assert out["refused"] == ["a1"]


def test_edits_of_a_server_that_is_away_stay():
    out = run(RUN + """
T.item(row("b1"), 8).setText("512"); T.item(row("a1"), 8).setText("512"); pump(.1)
w.server_interfaces[1]["online"] = False; restarted()
w.apply_stream(); pump(.2)
say(sent=restarted(), left=sorted(w._dirty_streams()), box=BOXES[-1][2])
w.server_interfaces[1]["online"] = True; w.apply_stream(); pump(.2)
say(again=restarted(), left2=sorted(w._dirty_streams()))
""")
    assert out["sent"] == [[0, ["a1"]]] and out["left"] == ["b1"] and "offline" in out["box"]
    assert out["again"] == [[1, ["b1"]]] and out["left2"] == []
