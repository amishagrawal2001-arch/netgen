"""Add Stream: the port is chosen in the window, one or several at once, and
what the window shows for each port is what is saved."""
import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402
from tests.ui_stream_ports import run  # noqa: E402


def A(n):
    return f"02:00:00:00:0a:0{n}"


def B(n):
    return f"02:00:00:00:0b:0{n}"


NONE = "00:00:00:00:00:00"
SAME = "Same as TX Port"


def test_it_opens_without_a_port_and_asks_for_one():
    out = run("""
def look(d):
    first = [d.windowTitle(), d.port_input.text(), d.buttons.button(QDialogButtonBox.Ok).text()]
    closed = ok(d); d.port_input.setText("TG 0 - ens1f0np0"); return first, closed, ok(d)
left(); nothing = dialog(w.open_add_stream_dialog, look)[0]
said = BOXES[:]; BOXES.clear()
left("TG 1"); server = dialog(w.open_add_stream_dialog, look)[0]
left("TG 1 - ens2f0np0"); port = dialog(w.open_add_stream_dialog, lambda d: d.port_input.text())[0]
say(nothing=nothing, server=server, port=port, said=said, state=state())
""")
    empty = [["Add Stream", "", "Add Stream"], False, True]
    assert out["nothing"] == empty and out["server"] == empty
    assert out["port"] == "TG 1 - ens2f0np0"
    assert out["said"] == [["warning", "No Port", "Choose the port that sends the stream."]]
    assert {port: len(found) for port, found in out["state"].items()} == {"TG 0 - ens1f0np0": 2}


def test_without_a_server_it_says_what_to_do():
    out = run_client("""
w.server_interfaces = []; w.update_server_tree(); pump(.3)
w.open_add_stream_dialog(); w.copied_streams = [{}]; w.paste_stream_to_interface()
say(boxes=BOXES)
""")
    assert [box[:2] for box in out["boxes"]] == [["information", "No Server"]] * 2
    assert "Add TGEN Chassis" in out["boxes"][0][2]


def test_every_selected_port_gets_a_stream_and_the_table_shows_it():
    """Only the first one got a stream."""
    out = run("""
left("TG 0 - ens1f0np0", "TG 0 - ens1f1np1", "TG 1 - ens1f0np0")
def look(d):
    ipv4(d)
    before = [d.buttons.button(QDialogButtonBox.Ok).text(), d._several_group.isVisible(), rows(d._several_table)]
    ok(d); return before
button, shown, table = dialog(w.open_add_stream_dialog, look)[0]
say(button=button, shown=shown, table=table, state=state(), ids=len({s["stream_id"] for s in everything()}), boxes=BOXES)
""")
    assert out["button"] == "Add 3 Streams" and out["shown"] and out["boxes"] == []
    assert out["state"] == {
        "TG 0 - ens1f0np0": [["Stream_1", SAME, False, A(0), NONE]],
        "TG 0 - ens1f1np1": [["Stream_2", SAME, False, A(1), NONE]],
        "TG 1 - ens1f0np0": [["Stream_3", SAME, False, B(0), NONE]]}
    assert out["ids"] == 3
    assert [[r[0], r[1], r[2], r[3], r[6], r[7]] for r in out["table"]] == [
        ["Stream_1", "TG 0 - ens1f0np0", "same port", "not measured", A(0), "not set"],
        ["Stream_2", "TG 0 - ens1f1np1", "same port", "not measured", A(1), "not set"],
        ["Stream_3", "TG 1 - ens1f0np0", "same port", "not measured", B(0), "not set"]]


def test_ports_in_pairs_send_to_each_other():
    out = run("""
def pairs(d):
    ipv4(d); d.port_input.setText("TG 0 - ens1f0np0, TG 0 - ens1f1np1, TG 0 - ens2f0np0")
    d.rx_port_dropdown.setCurrentText("Each other, in pairs")
    odd = d._several_hint.text(), d._several_table.isVisible(), ok(d), BOXES[:]
    d.port_input.setText("TG 0 - ens1f0np0, TG 0 - ens1f1np1")
    return odd, [r[3:6] for r in rows(d._several_table)], ok(d)
left(); say(got=dialog(w.open_add_stream_dialog, pairs)[0], state=state())
""")
    (hint, table, closed, boxes), rows, saved = out["got"]
    assert "even number" in hint and not table and not closed and saved
    assert hint in boxes[0][2]
    assert out["state"] == {
        "TG 0 - ens1f0np0": [["Stream_1", "TG 0 - ens1f1np1", True, A(0), A(1)]],
        "TG 0 - ens1f1np1": [["Stream_2", "TG 0 - ens1f0np0", True, A(1), A(0)]]}
    assert rows[0][0] == rows[1][0] == "measured" and rows[0][1:] == rows[1][:0:-1]


def test_loss_is_measured_on_a_port_of_another_server_too():
    """The port of another server was looked for on the sending one: nothing
    arrived there, so all was lost. Now that server counts."""
    out = run("""
left("TG 0 - ens1f0np0")
def look(d):
    box, loss, seen = d.rx_port_dropdown, d.flow_tracking_checkbox, []
    items = [box.itemText(i) for i in range(box.count())]
    for rx in ("TG 0 - ens2f0np0", "Same as TX Port", "TG 1 - ens1f0np0"):
        box.setCurrentText(rx)
        seen.append([box.currentText(), loss.isChecked(), loss.isEnabled(), d._loss_hint.text(), d.mac_destination_address.text()])
    return items, seen, ok(d)
items, seen, _ = dialog(w.open_add_stream_dialog, look)[0]
w.start_stream(); pump(.2)
(_, _, body), = asked("start"); (sent,), = body["streams"].values()
say(items=items, seen=seen, state=state(), there=sent.get("rx_elsewhere"), flow=[T.cellWidget(0, 15).currentText(), T.cellWidget(0, 15).isEnabled(), T.cellWidget(0, 15).toolTip()],
    sent=[sent["rx_port"], sent["flow_tracking_enabled"], sent["protocol_selection"].get("flow_tracking_enabled"), sent["name"]])
""")
    assert out["items"][0] == SAME and "TG 0 - ens1f0np0" not in out["items"]
    assert out["items"][1].startswith("TG 0 - ") and "TG 1 - ens1f0np0" in out["items"]
    near, same, far = out["seen"]
    assert near[1:3] == [True, True] and near[4] == A(2)
    assert same[1:3] == [False, False] and "Choose an RX port" in same[3]
    assert same[4] != A(0), "the MAC of the sender"
    assert far[1:3] == [True, True] and far[4] == B(0)
    assert far[3].startswith("Sent to the MAC of ens1f0np0.")
    assert out["state"]["TG 0 - ens1f0np0"] == [["Stream_1", "TG 1 - ens1f0np0", True, A(0), B(0)]]
    assert out["flow"] == ["Yes", True, ""]
    assert out["there"]["not_counted"].startswith("TG 1 runs an older netgen"), "it gives no ticket"
    # What a sender that is older too makes of it
    assert out["sent"][:2] == [SAME, False] and not out["sent"][2] and out["sent"][3] == "Stream_1"


def test_the_macs_follow_the_ports_until_one_is_typed():
    out = run("""
left("TG 0 - ens1f0np0")
def look(d):
    def now(): return d.mac_source_address.text(), d.mac_destination_address.text()
    seen = [now()]
    d.rx_port_dropdown.setCurrentText("TG 0 - ens1f1np1"); seen.append(now())
    d.port_input.setText("TG 1 - ens2f0np0"); seen.append(now())
    d.mac_destination_address.selectAll(); QTest.keyClicks(d.mac_destination_address, "02:11:22:33:44:55")
    d.rx_port_dropdown.setCurrentText("TG 1 - ens1f0np0"); seen.append(now())
    d.mac_destination_auto_btn.click(); seen.append(now())
    return seen, d.mac_destination_auto_btn.text(), d.mac_destination_auto_btn.toolTip()
say(got=dialog(w.open_add_stream_dialog, look)[0], asked=len(asked("mac")), window=IN_WINDOW)
""")
    seen, button, tip = out["got"]
    assert seen[0][0] == A(0) and seen[0][1] != A(0)
    assert seen[1:] == [[A(0), A(1)], [B(2), A(1)], [B(2), "02:11:22:33:44:55"], [B(2), B(0)]]
    assert button == "Use port MAC" and "TG 1 - ens1f0np0" in tip
    assert out["asked"] == 0, "they are in the lists that the client has"


def test_macs_that_count_are_different_on_each_port():
    out = run("""
left("TG 0 - ens1f0np0", "TG 0 - ens1f1np1")
def look(d):
    ipv4(d); d.mac_source_mode.setCurrentText("Increment"); d.mac_source_count.setText("100")
    hint = d.mac_source_address.text(), d.mac_source_address.placeholderText()
    ok(d); return hint
say(hint=dialog(w.open_add_stream_dialog, look)[0], macs=[macs(s)[0] for s in everything()])
""")
    assert out["hint"] == ["", "MAC of each TX port"]
    assert out["macs"] == ["02:0a:00:00:00:01", "02:0a:01:00:00:01"]


def test_no_dpdk_receiver_that_nobody_chose():
    """Each Start of a plain stream brought a box about it."""
    out = run("""
left("TG 0 - ens1f0np0")
def look(d):
    ipv4(d); d.rx_port_dropdown.setCurrentText("TG 0 - ens2f0np0"); pump(.3)
    quiet, seen = len(asked("rx_engine_advice")), []
    for engine in ("dpdk", "scapy"):
        d.engine_combo.setCurrentIndex(d.engine_combo.findData(engine)); pump(.3)
        seen.append(d.rx_engine_combo.currentData())
    ok(d); return quiet, seen
quiet, seen = dialog(w.open_add_stream_dialog, look)[0]
say(quiet=quiet, seen=seen, saved=everything()[0]["rx_engine"])
""", """
SERVERS[0].answers["/api/interfaces/ens2f0np0/rx_engine_advice"] = {"recommended": "dpdk"}
""")
    assert out["quiet"] == 0 and out["saved"] == "scapy"
    assert out["seen"] == ["dpdk", "scapy"], "only where DPDK sends"


def test_new_streams_are_seen_selected_and_start_at_once():
    out = run("""
left("TG 1 - ens1f0np0"); w._stream_filter_input.setText("old"); pump(.1)
add(lambda d: (ipv4(d), d.port_input.setText("TG 0 - ens2f0np0, TG 0 - ens1f1np1")))
say(left=sorted(w._selected_port_names()), chosen=chosen(), filter=w._stream_filter_input.text(),
    column=[T.item(r, 1).text() for r in range(T.rowCount())], hidden=[T.isRowHidden(r) for r in range(T.rowCount())])
w.start_stream(); pump(.3)
say(started=sorted(s["name"] for n, _, body in asked("start") for l in body["streams"].values() for s in l), boxes=BOXES)
""", """
STREAMS["TG 1 - Port: ens1f0np0"] = [stream("old", "old")]; write_session()
""")
    assert out["left"] == ["TG 0 - ens1f1np1", "TG 0 - ens2f0np0", "TG 1 - ens1f0np0"]
    assert out["chosen"] == out["started"] == ["Stream_1", "Stream_2"]
    assert out["filter"] == "" and out["hidden"] == [False] * 3 and out["boxes"] == []
    assert sorted(out["column"]) == out["left"], "two servers have ports of the same name"


def test_one_server_needs_no_tg_in_the_table():
    out = run_client("""
def go():
    d = app.activeModalWidget(); d.port_input.setText("TG 0 - ens1f0np0"); d.buttons.button(QDialogButtonBox.Ok).click()
QTimer.singleShot(50, go); w.open_add_stream_dialog()
say(column=w.stream_table.item(0, 1).text())
""")
    assert out["column"] == "ens1f0np0"


def test_names_that_are_empty_or_taken():
    out = run("""
left("TG 0 - ens1f0np0")
add(ipv4); add(ipv4); quiet = BOXES[:]
add(lambda d: d.stream_name.setText("web")); quiet += BOXES
add(lambda d: d.stream_name.setText("web")); told = BOXES[:]
add(lambda d: (d.port_input.setText("TG 0 - ens1f0np0, TG 0 - ens1f1np1"), d.stream_name.setText("web")))
say(names={key: [s[0] for s in l] for key, l in state().items()}, quiet=quiet, told=told, several=BOXES)
""")
    assert out["names"] == {"TG 0 - ens1f0np0": ["Stream_1", "Stream_2", "web", "web_1", "web_2"],
                            "TG 0 - ens1f1np1": ["web_3"]}
    assert out["quiet"] == out["several"] == []
    (_, title, text), = out["told"]
    assert title == "Stream name changed" and "'web'" in text and "'web_1'" in text


def test_an_offline_server_a_port_that_is_down_and_an_rx_port_that_sends():
    out = run("""
for _ in range(2): w.poll_server_health(); pump(.4)
wait(lambda: not w.server_interfaces[1]["online"]); w.update_server_tree(); pump(.5)
def look(d):
    d.port_input.setText("TG 1 - ens1f0np0"); away = d._port_hint.text(), d._port_hint.isVisible()
    states = {f"{tg} - {name}": state for tg, _, ports in d._ports.servers for name, state, _ in ports}
    d.port_input.setText("TG 0 - ens1f0np0"); d.rx_port_dropdown.setCurrentText("TG 0 - ens2f0np0")
    d.port_input.setText("TG 0 - ens2f0np0")
    return away, states, d.rx_port_dropdown.currentText(), d._port_hint.text(), ok(d), BOXES[-1:]
left(); say(got=dialog(w.open_add_stream_dialog, look)[0], state=state())
""", """
SERVERS[1].answers = {}
""")
    away, states, rx, problem, closed, boxes = out["got"]
    assert away == ["TG 1 is offline. The stream is saved and can be started when it is back.", True]
    assert states["0 - ens3f0"] == "down" and states["0 - ens1f0np0"] == ""
    assert rx.startswith("TG 0 - ens2f0np0"), "no silent change"
    assert problem == "TG 0 - ens2f0np0 is also the TX port. Choose another RX port."
    assert not closed and out["state"] == {} and problem in boxes[0][2]


def test_rdma_sends_from_one_port_only():
    out = run("""
left("TG 0 - ens1f0np0", "TG 0 - ens1f1np1")
def look(d):
    d.engine_combo.setCurrentIndex(d.engine_combo.findData("rdma")); return d._several_hint.text(), ok(d)
say(got=dialog(w.open_add_stream_dialog, look)[0], state=state())
""")
    assert out["got"] == ["RDMA sends from one port only.", False] and out["state"] == {}


def test_what_could_not_start_is_said_in_words():
    out = run("""
left("TG 0 - ens1f0np0"); add(ipv4); w.start_stream(); pump(.2); say(boxes=BOXES)
""", """
SERVERS[0].answers["/api/traffic/start"] = lambda r: (409, {
    "error": "", "started_streams": [], "refused_streams": [
        {"stream_id": s["stream_id"], "error": "ens1f0np0 is in use"}
        for rows in r.body["streams"].values() for s in rows]})
""")
    (_, _, text), = out["boxes"]
    assert "Stream_1: ens1f0np0 is in use" in text
    assert "{" not in text and "HTTP" not in text
