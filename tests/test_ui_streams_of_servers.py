"""The stream table shows the streams of the servers whose Select box is
ticked and that are online. A server that the user marked offline stays so."""
import pytest

pytest.importorskip("PyQt5")
from tests.ui_streams import LIVE, run  # noqa: E402

HELP = LIVE + """
def tick(n, on=True):
    w.server_tree.itemWidget(w.server_tree.topLevelItem(n), 2).setChecked(on); pump(.3)
def lamp(n):
    return w.server_interfaces[n]["status_label_widget"].toolTip()
def text():
    return w._stream_empty_label.text() if w._stream_empty_label.isVisible() else ""
def chip():
    return w._stream_count_chip.text().split("</b>")[-1].strip()
"""


def test_only_the_streams_of_ticked_servers_are_shown():
    out = run("""
say(all=sids(), chip=chip(), text=text())
tick(1, False); say(one=sids(), one_chip=chip())
w.server_tree.topLevelItem(1).setSelected(True); pump(.4)
say(highlighted=sids())
w.server_tree.clearSelection(); w.update_stream_table(); pump(.7)
say(rebuilt=sids())
tick(0, False); say(none=sids(), none_chip=chip(), none_text=text())
w._stream_filter_input.setText("one"); say(filtered=[sids(), text()])
tick(1); say(both=[sids(), text()])
w._stream_filter_input.setText(""); say(back=[sids(), text()])
w.start_all_streams(); pump(.4); say(started=sent("start"))
""", HELP)
    assert out["all"] == ["a1", "a2", "b1", "b2", "b3"]
    assert out["chip"] == "running · 5 total" and out["text"] == ""
    assert out["one"] == out["rebuilt"] == ["a1", "a2"]
    assert "a1" in out["one"] and "b1" not in out["highlighted"]
    assert out["one_chip"] == "running · 5 total · 3 hidden"
    assert out["none"] == [] and "5 hidden" in out["none_chip"]
    assert out["none_text"] == (
        "TG 0 is not selected. Tick its Select box on the left to see its 2 streams.\n"
        "TG 1 is not selected. Tick its Select box on the left to see its 3 streams.")
    assert out["filtered"][0] == [] and "not selected" in out["filtered"][1]
    assert out["both"] == [["b1"], ""]
    assert out["back"] == [["b1", "b2", "b3"], ""]
    assert out["started"] == [[1, ["b1", "b2", "b3"]]]


def test_with_one_server_its_streams_are_hidden_too():
    """Its rows have the port only, without "TG 0"."""
    out = run("""
say(shown=sids()); tick(0, False); say(hidden=sids(), text=text())
w.server_tree.topLevelItem(0).setSelected(True); pump(.4); say(highlighted=sids())
tick(0); say(again=sids())
""", HELP + """
del SERVERS[1], STREAMS["TG 1 - Port: ens1f0np0"], STREAMS["TG 1 - Port: ens2f0np0"]
STREAMS["TG 0 - Port: ens1f0np0"].pop()
write_session()
""", rows=1)
    assert out["shown"] == out["again"] == ["a1"]
    assert out["hidden"] == out["highlighted"] == []
    assert out["text"] == ("TG 0 is not selected. Tick its Select box on the "
                           "left to see its stream.")


def test_a_pasted_stream_can_be_seen():
    out = run("""
tick(1, False); T.selectRow(row("a1")); w.copy_selected_stream()
pick((1, 2)); w.paste_stream_to_interface(); pump(1)
say(ticked=[s["tg_id"] for s in w.selected_servers], shown=sids(), rows=T.rowCount())
""", HELP)
    assert sorted(out["ticked"]) == [0, 1]
    assert len(out["shown"]) == out["rows"] == 1 and out["shown"] != ["a1"]


def test_the_streams_of_a_dead_server_go_and_come_back():
    """It was shown as online for up to 24 s."""
    out = run("""
away(SERVERS[1]); t = time.monotonic()
wait(lambda: lamp(1) == "Offline", 12); took = time.monotonic() - t; pump(.1)
say(took=took, shown=sids(), chip=chip())
tick(0, False); say(text=text())
away(SERVERS[1], False); t = time.monotonic()
wait(lambda: lamp(1) == "Online", 12); say(back_after=time.monotonic() - t)
pump(.1); say(back=sids())
""", HELP)
    assert out["took"] < 6 and out["back_after"] < 8
    assert out["shown"] == ["a1", "a2"] and "3 hidden" in out["chip"]
    assert "TG 1 is offline. Its 3 streams will be back when it answers." in out["text"]
    assert out["back"] == ["b1", "b2", "b3"]


def test_a_server_that_was_marked_offline_stays_offline():
    """The next poll made it green again, 2 seconds later."""
    out = run("""
tick(0, False); w.mark_selected_servers_offline(); said = BOXES[-1][2]
SERVERS[1].asked.clear(); pump(6); w.poll_server_health(); w.update_server_tree(); pump(1)
say(said=said, lamp=lamp(1), shown=sids(), text=text(), asked=len(SERVERS[1].asked),
    can=w.make_server_online_action.isEnabled(), other=lamp(0))
w.make_server_online_action.trigger()
wait(lambda: lamp(1) == "Online" and sids()); pump(3)
say(lamp2=lamp(1), shown2=sids(), kept=w.server_interfaces[1].get("kept_offline"))
""", HELP)
    assert "TG 1" in out["said"] and "TG 0" not in out["said"]
    assert out["lamp"].startswith("Marked offline") and out["other"] == "Online"
    assert out["shown"] == [] and out["asked"] == 0 and out["can"]
    assert "TG 1 is marked offline. Server > Make Selected Servers Online" in out["text"]
    assert out["lamp2"] == "Online" and out["shown2"] == ["b1", "b2", "b3"]
    assert out["kept"] is None
