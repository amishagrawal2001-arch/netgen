"""Add and Edit Stream: Enter does not save by accident, and Esc does not
throw work away."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.ui_stream_ports import run  # noqa: E402

LOOK = r'''
def new(look): left("TG 0 - ens1f0np0"); BOXES.clear(); return dialog(w.open_add_stream_dialog, look)[0]
'''


def test_enter_ends_the_field_and_ctrl_return_saves():
    out = run(LOOK + """
def look(d):
    ipv4(d); got = []; d.source_field.setText("10.0.0.7")
    for field in (d.stream_name, d.frame_size, d.details_field):
        field.setFocus(); done = []; field.editingFinished.connect(lambda: done.append(1))
        for key in (Qt.Key_Return, Qt.Key_Enter): QTest.keyClick(field, key); pump(.02)
        got.append([d.isVisible(), len(done) > 0])
    d.tabs.setCurrentIndex(3); d.stream_pps_rate.setFocus(); QTest.keyClick(d.stream_pps_rate, Qt.Key_Return); got.append(d.isVisible())
    d.activateWindow(); QTest.keyClick(d.stream_pps_rate, Qt.Key_Return, Qt.ControlModifier); pump(.1)
    return got, d.isVisible(), d.result()
say(got=new(look), added=len(everything()), boxes=BOXES)
""")
    got, open_, result = out["got"]
    assert got == [[True, True]] * 3 + [True]
    assert not open_ and result == 1 and out["added"] == 1 and out["boxes"] == []


def test_leaving_asks_only_when_something_would_be_lost():
    out = run(LOOK + """
ANSWER = [QMessageBox.Cancel]
def ask(parent, title, text, *more): BOXES.append(["question", title, text]); return ANSWER[0]
QMessageBox.question = staticmethod(ask)
def leave(change, how="esc"):
    def todo(d):
        pump(.3); change(d); pump(.05); BOXES.clear(); ANSWER[0] = QMessageBox.Cancel
        go = {"esc": lambda: QTest.keyClick(d, Qt.Key_Escape), "cancel": d.buttons.button(QDialogButtonBox.Cancel).click, "close": d.close}[how]
        go(); stays = d.isVisible(); asked = [b[2] for b in BOXES]
        if stays: ANSWER[0] = QMessageBox.Discard; go()
        return asked, stays, d.isVisible()
    return todo
nothing = lambda d: None
def rx(d): d.rx_port_dropdown.setCurrentIndex(2)
got = {"new": new(leave(nothing)), "looked": new(leave(lambda d: [d.tabs.setCurrentIndex(n) for n in range(6)])),
       "engine and back": new(leave(lambda d: [d.engine_combo.setCurrentIndex(n) for n in (1, 0)])),
       "name": new(leave(lambda d: d.stream_name.setText("web"))), "cancel": new(leave(lambda d: d.l3_ipv6.setChecked(True), "cancel")),
       "close": new(leave(rx, "close"))}
def open_edit(todo): select("s1"); return dialog(w.edit_selected_stream, todo)[0]
got["edit"] = open_edit(leave(nothing, "cancel")); got["edit changed"] = open_edit(leave(lambda d: d.frame_size.setText("99")))
got["mac typed"] = open_edit(leave(lambda d: (d.mac_source_address.setText("02:00:00:00:00:77"), d.mac_source_address.textEdited.emit("02:00:00:00:00:77"))))
say(got=got, streams=[s["protocol_selection"]["frame_size"] for s in everything()])
""", more="""
STREAMS["TG 0 - Port: ens1f0np0"] = [stream("s1", "web_1", "TG 0 - Port: ens2f0np0")]; write_session()
""")
    got, new, edit = out["got"], "Discard this stream?", "Discard the changes of this stream?"
    for quiet in ("new", "looked", "engine and back", "edit"):
        assert got[quiet] == [[], False, False], quiet
    for asks, text in (("name", new), ("cancel", new), ("close", new), ("edit changed", edit), ("mac typed", edit)):
        assert got[asks] == [[text], True, False], asks
    assert out["streams"] == ["128"]


def test_leaving_edit_asks_about_a_mac_that_the_user_replaced():
    """"Use port MAC" and an emptied address were lost without a question."""
    out = run(LOOK + """
QMessageBox.question = staticmethod(lambda parent, title, text, *more: (BOXES.append(text), QMessageBox.Discard)[1])
def leave(change):
    def todo(d):
        pump(.3); d.tabs.setCurrentIndex(1); BOXES.clear(); change(d); pump(.05); shown = d.mac_source_address.text()
        QTest.keyClick(d, Qt.Key_Escape); return shown, len(BOXES), d.isVisible()
    select("s1"); return dialog(w.edit_selected_stream, todo)[0]
def emptied(d): field = d.mac_source_address; field.setFocus(); field.selectAll(); QTest.keyClick(field, Qt.Key_Delete)
def emptied_and_left(d): emptied(d); d.mac_destination_address.setFocus()
def there_and_back(d): d.mac_source_auto_btn.click(); emptied_and_left(d)
def other_mode(d): d.mac_source_mode.setCurrentIndex(1); d.mac_source_mode.setCurrentIndex(0)
say(port=leave(lambda d: d.mac_source_auto_btn.click()), empty=leave(emptied), left=leave(emptied_and_left), back=leave(there_and_back),
    mode=leave(other_mode), destination=leave(lambda d: d.mac_destination_auto_btn.click()), macs=macs(model("s1")), own=mac(0, "ens1f0np0"))
""", more="""
STREAMS["TG 0 - Port: ens1f0np0"] = [stream("s1", "web_1", "TG 0 - Port: ens2f0np0", src="02:11:22:33:44:55", dst="")]; write_session()
""")
    assert out["port"] == [out["own"], 1, False] and out["empty"] == ["", 1, False] and out["destination"][1] == 1
    # The address of the stream is there again: nothing would be lost.
    assert out["left"] == out["back"] == out["mode"] == ["02:11:22:33:44:55", 0, False]
    assert out["macs"] == ["02:11:22:33:44:55", ""]
