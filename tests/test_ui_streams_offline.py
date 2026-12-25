"""The stream table while a server is away: the user can work in it, and is
told what did not reach the server."""
import pytest

pytest.importorskip("PyQt5")
from tests.ui_streams import LIVE, run  # noqa: E402

OFFLINE = LIVE + """
def offline(*numbers):
    '''These servers stop answering, and the client notices.'''
    for n in numbers:
        away(SERVERS[n])
    w.poll_server_health(); pump(.4); w.poll_server_health()
    return wait(lambda: not any(w.server_interfaces[n]["online"] for n in numbers))
def save(change=lambda d: None):
    '''Press Save in the dialog that opens next.'''
    def go():
        d = app.activeModalWidget()
        if d is None:
            return QTimer.singleShot(20, go)
        change(d)
        d.buttons.button(QDialogButtonBox.Ok).click()
    QTimer.singleShot(0, go)
"""
MORE = """
STREAMS["TG 1 - Port: ens2f0np0"] += [
    stream(f"x{i}", f"flow-{i}") for i in range(30)]
write_session()
"""


def test_the_table_stays_as_it_is_while_no_server_answers():
    """It was built again every 2 s: slow, and the user lost the place."""
    out = run("""
SERVERS[1].answers["/api/streams/stats"] = live("b1")
T.selectRow(row("b1")); w.start_stream(); pump(.3)
say(before=w._stream_count_chip.text(), gone=offline(0, 1)); pump(.6)
built = []
real = w._do_update_stream_table
w._do_update_stream_table = lambda: (built.append(1), real())
bar = T.verticalScrollBar()
T.setCurrentCell(row("x20"), 2); T.scrollToItem(T.item(row("x25"), 2)); pump(.1)
def place():
    return [bar.value(), T.currentRow(),
            [i.row() for i in T.selectionModel().selectedRows()]]
at = place(); pump(4.5)
say(built=len(built), at=at, after=place(), dots=[dot("b1"), dot("a1")],
    chip=w._stream_count_chip.text())
w.streams["TG 1 - Port: ens2f0np0"].pop(); w.update_stream_table(); pump(.7)
say(rows=T.rowCount())
""", OFFLINE + MORE, rows=35)
    assert out["gone"] and "<b>1</b> running" in out["before"]
    assert out["built"] == 0
    assert out["at"][0] > 0 and out["at"] == out["after"]
    assert out["dots"] == ["Server offline"] * 2
    assert "<b>0</b> running · 35 total" in out["chip"]
    assert out["rows"] == 34


def test_edit_keeps_an_rx_port_whose_server_is_away():
    """The list had only the ports of online servers, so Save stored the TX
    port."""
    out = run("""
say(gone=offline(1))
shown = {}
def edit(sid, change=lambda d: None):
    def look(d):
        box = d.rx_port_dropdown
        shown[sid] = box.currentText(), [box.itemText(i) for i in range(box.count())]
        change(d)
    save(look); T.selectRow(row(sid)); w.edit_selected_stream(); pump(.7)
for s in ("a1", "a2", "b1", "b2", "b3"):
    edit(s)
say(shown=shown, kept={s: model(s).get("rx_port") for s in shown}, boxes=BOXES)
edit("b1", lambda d: d.rx_port_dropdown.setCurrentText("Same as TX Port"))
say(chosen=model("b1")["rx_port"])
""", OFFLINE + """
rx = {"a1": "TG 1 - Port: ens3f0np0", "a2": "TG 1 - Port: ens1f0np0",
      "b1": "TG 1 - Port: ens3f0np0", "b2": "TG 1 - Port: gone0",
      "b3": "TG 1 - Port: ens2f0np0"}
for l in STREAMS.values():
    for s in l:
        s["rx_port"] = rx[s["stream_id"]]
write_session()
""")
    rx = {"a1": "TG 1 - Port: ens3f0np0", "a2": "TG 1 - Port: ens1f0np0",
          "b1": "TG 1 - Port: ens3f0np0", "b2": "TG 1 - Port: gone0",
          "b3": "TG 1 - Port: ens2f0np0"}
    assert out["gone"] and out["kept"] == rx and out["boxes"] == []
    assert {s: v[0] for s, v in out["shown"].items()} == {
        "a1": "TG 1 - ens3f0np0", "a2": "TG 1 - ens1f0np0", "b1": "TG 1 - ens3f0np0",
        "b2": "TG 1 - gone0 (not in the list now)", "b3": "Same as TX Port"}
    for text, items in out["shown"].values():
        assert items.count(text) == 1
        assert "TG 0 - ens3f0np0" in items
    assert "TG 1 - ens2f0np0" in out["shown"]["b1"][1]
    assert out["chosen"] == "Same as TX Port"


def test_apply_says_what_an_offline_server_did_not_get():
    """It said nothing and dropped the mark of unapplied edits."""
    out = run("""
for n in (0, 1):
    SERVERS[n].answers["/api/streams/stats"] = live(*("a1",) if n == 0 else ("b1", "b2"))
for s in ("a1", "b1", "b2"):
    T.selectRow(row(s)); w.start_stream(); pump(.2)
say(gone=offline(1))
def tip():
    return w.apply_stream_button.toolTip()
T.item(row("a1"), 8).setText("777"); T.item(row("b1"), 8).setText("999")
save(lambda d: d.frame_size.setText("555"))
T.selectRow(row("b2")); w.edit_selected_stream(); pump(.7)
say(before=tip()); SERVERS[1].asked.clear()
w.apply_stream(); pump(.6)
say(first=[tip(), sent("restart")], boxes=BOXES[:]); BOXES.clear()
away(SERVERS[1], False); w.poll_server_health()
say(back=wait(lambda: dot("b1") == "Running")); w.apply_stream(); pump(.6)
say(second=[tip(), sent("restart")[1:]], quiet=BOXES, size={
    s["stream_id"]: s["protocol_selection"]["frame_size"]
    for _, path, body in SERVERS[1].asked if path == "/api/traffic/restart"
    for s in body["streams"]})
""", OFFLINE)
    assert out["gone"] and "3 unapplied" in out["before"]
    tip, sent = out["first"]
    assert "2 unapplied" in tip and sent == [[0, ["a1"]]]
    (_, _, text), = out["boxes"]
    assert "TG 1 is offline" in text and "one, two" in text
    assert "TG 0" not in text
    assert out["back"] and out["quiet"] == []
    assert "unapplied" not in out["second"][0]
    assert out["second"][1] == [[0, ["a1"]], [1, ["b1", "b2"]]]
    assert out["size"] == {"b1": "999", "b2": "555"}


def test_start_all_keeps_its_message_short():
    """It had a paragraph for each stream, so OK was below the screen."""
    out = run("""
say(gone=offline(1)); w.start_all_streams(); pump(.3)
say(start=sent("start"), text=BOXES[-1][2], boxes=len(BOXES))
""", OFFLINE + MORE + """
STREAMS["TG 0 - Port: ens1f0np0"] += [stream(f"p{i}", f"pcap-{i}", pcap_stream={
    "pcap_enabled": True, "pcap_file_path": "/none.pcap"}) for i in range(9)]
write_session()
""", rows=44)
    assert out["gone"] and out["boxes"] == 1
    assert out["start"] == [[0, ["a1", "a2"]]]
    lines = [line for line in out["text"].split("\n") if line]
    assert len(lines) == 3
    assert ("TG 1 is offline: 33 stream(s) not started (one, two, three and "
            "30 more)") in out["text"]
    assert "The PCAP file is missing: 9 stream(s)" in out["text"]


def test_save_in_edit_without_a_change_is_no_unapplied_edit():
    out = run("""
def edit(change=lambda d: None):
    save(change); T.selectRow(row("a1")); w.edit_selected_stream(); pump(.5)
def marked():
    return "unapplied" in w.apply_stream_button.toolTip()
edit(); w.clear_dirty_streams()     # now it is as the dialog writes it
edit(); say(same=marked())
edit(lambda d: d.frame_size.setText("555")); say(changed=marked(), boxes=BOXES)
""", OFFLINE)
    assert not out["same"] and out["changed"] and out["boxes"] == []
