"""Two servers with the same port names and streams of the same names: what
the user does to one of them never reaches the other."""
import pytest

pytest.importorskip("PyQt5")
from tests.ui_streams import run  # noqa: E402


def test_start_and_stop_act_on_the_server_of_the_row():
    out = run("""
T.selectRow(row("b1")); w.start_stream(); pump(.3)
say(start=sent("start"), running=[s for s in "a1 a2 b1 b2 b3".split()
                                  if model(s)["status"] == "running"])
T.selectRow(row("b1")); w.stop_stream(); pump(.3)
say(stop=sent("stop"), after=model("b1")["status"])
""")
    assert out["start"] == [[1, ["b1"]]] and out["running"] == ["b1"]
    assert out["stop"] == [[1, ["b1"]]] and out["after"] == "stopped"


def test_apply_changes_only_the_stream_of_the_row():
    """It wrote the row of the second server into the stream of the first:
    name, size and id."""
    out = run("""
pick((1, 0)); shown = sids()
before = [dict(model(s), ps=dict(model(s)["protocol_selection"]))
          for s in ("a1", "a2")]
T.item(row("b1"), 2).setText("video"); T.item(row("b1"), 8).setText("256")
w.apply_stream(); pump(.6)
say(shown=shown, same=all(
        model(b["stream_id"])["protocol_selection"][k] == v
        for b in before for k, v in b["ps"].items()),
    ids=[[s["stream_id"] for s in l] for l in w.streams.values()],
    names=[model(s)["name"] for s in ("a1", "a2", "b1", "b2")],
    size=[model(s)["frame_size"] for s in ("a1", "b1")])
""")
    assert out["shown"] == ["b1", "b2"] and out["same"]
    assert out["ids"] == [["a1", "a2"], ["b1", "b2"], ["b3"]]
    assert out["names"] == ["one", "two", "video", "two"]
    assert out["size"] == ["128", "256"]


def test_a_row_whose_stream_is_gone_reaches_no_other_one():
    """The table is redrawn a moment after a change; until then a row can
    belong to a stream that is not there any more."""
    out = run("""
w.streams["TG 1 - Port: ens1f0np0"] = []
del w.streams["TG 0 - Port: ens1f0np0"][1]
before = json.dumps(model("a1"))
def edit(*a, **k):
    say(edited=True)
import traffic_client.stream_control as sc
sc.AddStreamDialog = edit
r = row("b1")
w.update_stream_table = lambda: None      # the row stays
for do in (w.start_stream, w.stop_stream, w.copy_selected_stream,
           w.edit_selected_stream, w.remove_selected_stream):
    T.selectRow(r); do()
T.cellWidget(r, 3).findChild(QCheckBox).click()
T.item(r, 8).setText("999"); pump(.2)
say(start=sent("start"), stop=sent("stop"), same=json.dumps(model("a1")) == before,
    ids=[[s["stream_id"] for s in l] for l in w.streams.values()],
    copied=len(getattr(w, "copied_streams", None) or []))
""")
    assert out["start"] == [] and out["stop"] == [] and out["same"]
    assert "edited" not in out and out["copied"] == 0
    assert out["ids"] == [["a1"], ["b3"]]       # Remove took the empty port away


def test_the_enabled_tick_is_kept_and_reaches_the_right_stream():
    """A tick was stored as 'not enabled', so the next refresh took it away
    and Start all left the stream out."""
    out = run("""
def box(sid):
    return T.cellWidget(row(sid), 3).findChild(QCheckBox)
box("b1").click(); pump(.1)
say(off=[model(s)["enabled"] for s in ("a1", "b1")])
box("b1").click(); pump(.1)
w._do_update_stream_table(); pump(.1)
say(on=[model(s)["enabled"] for s in ("a1", "b1")], ticked=box("b1").isChecked(),
    ps=model("b1")["protocol_selection"]["enabled"])
w.start_all_streams(); pump(.2)
say(start=sent("start"), boxes=BOXES)
""")
    assert out["off"] == [True, False] and out["on"] == [True, True]
    assert out["ticked"] and out["ps"] is True
    assert out["start"] == [[0, ["a1", "a2"]], [1, ["b1", "b2", "b3"]]]
    assert out["boxes"] == []
