"""Edit Stream on another port, also while the stream runs, and Paste."""
import pytest

pytest.importorskip("PyQt5")
from tests.ui_stream_ports import run  # noqa: E402

NONE = "00:00:00:00:00:00"
SAME = "Same as TX Port"
ROUTER = "02:99:99:99:99:01"
ONE = """
STREAMS["TG 0 - Port: ens1f0np0"] = [stream("s1", "web_1", "TG 0 - Port: ens2f0np0",
    src=mac(0, "ens1f0np0"), dst=mac(0, "ens2f0np0"), flow_tracking_enabled=True)]
"""
RUNS = """
def runs():
    global runs_n; runs_n += 1000
    return {"active_streams": [{"stream_id": "s1", "stream_name": "web_1", "interface": "ens1f0np0",
        "status": "running", "tx_count": runs_n, "rx_count": runs_n}]} if on else {"active_streams": []}
runs_n, on = 1000, False
def running():
    global on
    select("s1"); w.start_stream(); on = True; pump(.2); LOG.clear()
"""
STATS = """
SERVERS[0].answers["/api/streams/stats"] = lambda request: globals()["runs"]() if "runs" in globals() else {"active_streams": []}
"""


def A(n):
    return f"02:00:00:00:0a:0{n}"


def B(n):
    return f"02:00:00:00:0b:0{n}"


def test_the_title_says_which_stream_and_how_many_were_selected():
    out = run("""
one = dialog(lambda: (select("s1"), w.edit_selected_stream()), lambda d: [d.windowTitle(), d.port_input.text(), d.buttons.button(QDialogButtonBox.Ok).text()])
three = dialog(lambda: (select("s1", "s2", "s3"), w.edit_selected_stream()), lambda d: d.windowTitle())
say(one=one[0], three=three[0])
""", ONE + """
STREAMS["TG 0 - Port: ens1f0np0"] += [stream("s2", "b"), stream("s3", "c")]; write_session()
""")
    assert out["one"] == ["Edit Stream - web_1", "TG 0 - ens1f0np0", "Save"]
    assert out["three"] == "Edit Stream - web_1 (first of 3 selected)"


def test_save_without_a_change_changes_nothing():
    """'Same as TX Port' became the name of the port, and Apply was marked."""
    out = run("""
before = json.dumps(everything(), sort_keys=True)
closed = [edit(sid) for sid in ("s1", "s2", "s3")]
say(closed=closed, same=json.dumps(everything(), sort_keys=True) == before, marked=marked(),
    column=[T.item(row(sid), 14).text() for sid in ("s1", "s2", "s3")])
edit("s2", lambda d: d.frame_size.setText("555"))
say(changed=marked(), rx=[model("s1")["rx_port"], model("s2")["rx_port"]])
""", ONE + """
STREAMS["TG 0 - Port: ens1f0np0"] += [stream("s2", "b", "TG 0 - Port: ens1f0np0"), stream("s3", "c")]; write_session()
""")
    assert out["closed"] == [True] * 3 and out["same"] and not out["marked"]
    assert out["column"] == ["TG 0 - ens2f0np0", SAME, SAME]
    assert out["changed"] and out["rx"] == ["TG 0 - Port: ens2f0np0", SAME]


def test_a_stream_moves_to_another_port_with_the_macs_of_its_ports_only():
    out = run("""
edit("s1", lambda d: d.port_input.setText("TG 0 - ens1f1np1")); first = state(), model("s1")["stream_id"], chosen()
edit("s2", lambda d: d.port_input.setText("TG 1 - ens1f0np0"))
say(first=first, second=state(), ids=[s["stream_id"] for s in everything()], asked=len(asked("stop", "start")), questions=ASKED)
""", ONE + """
STREAMS["TG 0 - Port: ens1f1np1"] = [stream("s2", "web_1", src=mac(0, "ens1f1np1"), dst="02:99:99:99:99:01")]; write_session()
""")
    state, sid, chosen = out["first"]
    assert sid == "s1" and chosen == ["web_2"]
    assert state == {"TG 0 - ens1f1np1": [["web_1", SAME, False, A(1), ROUTER],
                                          ["web_2", "TG 0 - ens2f0np0", True, A(1), A(2)]]}
    assert out["second"]["TG 1 - ens1f0np0"] == [["web_1", SAME, False, B(0), ROUTER]]
    assert out["ids"][0] == "s1" and out["ids"][1] != "s2", "the former server knows the old id"
    assert out["asked"] == 0 and out["questions"] == []


@pytest.mark.parametrize("port, server", [("TG 0 - ens1f1np1", 0), ("TG 1 - ens1f0np0", 1)])
def test_a_running_stream_is_stopped_before_it_moves(port, server):
    """The old port went on sending, and nothing could stop it."""
    out = run(RUNS + f"""
running(); ANSWERS.append("Move and start"); on = False
edit("s1", lambda d: d.port_input.setText("{port}")); pump(.3)
say(asked=ASKED, sent=asked("stop", "start", "restart"), state=list(state()), stream=everything()[0], marked=marked(), boxes=BOXES)
""", ONE + STATS + "write_session()")
    assert out["asked"] == [[f"web_1 is running on TG 0 - ens1f0np0. Move it to {port}?",
                             ["Move and start", "Move, do not start", "Cancel"]]]
    (where, what, stop), (new, then, start) = out["sent"]
    assert (where, what, new, then) == (0, "stop", server, "start")
    assert [(s["interface"], s["stream_id"]) for s in stop["streams"]] == [("ens1f0np0", "s1")]
    ((key, (sent,)),) = start["streams"].items()
    assert key == port.replace(" - ", " - Port: ") and sent["interface"] == port.split(" - ")[1]
    assert (sent["stream_id"] == "s1") == (server == 0)
    assert out["state"] == [port] and out["stream"]["status"] == "running"
    assert not out["marked"] and out["boxes"] == []


def test_a_running_stream_can_stay_or_move_without_a_start():
    out = run(RUNS + """
running(); ANSWERS += ["Cancel", "Move, do not start"]; seen = []
def first(d):
    d.port_input.setText("TG 0 - ens1f1np1"); d.frame_size.setText("555"); ok(d)
def again(d):       # Cancel leads back to the dialog
    seen.extend([list(state()), d.port_input.text(), d.frame_size.text()]); ok(d)
select("s1"); dialog(w.edit_selected_stream, first, again); on = False; pump(.2)
say(seen=seen, state=list(state()), status=everything()[0]["status"], sent=[what for _, what, _ in asked("stop", "start", "restart")])
""", ONE + STATS + "write_session()")
    assert out["seen"] == [["TG 0 - ens1f0np0"], "TG 0 - ens1f1np1", "555"]
    assert out["state"] == ["TG 0 - ens1f1np1"] and out["status"] == "stopped"
    assert out["sent"] == ["stop"]


def test_a_stream_that_the_server_does_not_stop_is_not_moved():
    out = run(RUNS + """
running(); ANSWERS.append("Move and start"); BOXES.clear()
SERVERS[0].answers["/api/traffic/stop"] = (500, {"error": "no"})
select("s1"); dialog(w.edit_selected_stream, lambda d: (d.port_input.setText("TG 0 - ens1f1np1"), ok(d)), lambda d: d.reject())
say(state=list(state()), status=model("s1")["status"], sent=[what for _, what, _ in asked("stop", "start", "restart")], boxes=BOXES)
""", ONE + STATS + "write_session()")
    assert out["state"] == ["TG 0 - ens1f0np0"] and out["status"] == "running"
    assert out["sent"] == ["stop"]
    (_, title, text), (_, _, leave) = out["boxes"]
    assert title == "Stream Not Moved" and leave == "Discard the changes of this stream?"
    assert text.startswith("The stream still runs on TG 0 - ens1f0np0 and was not moved: ")
    assert "HTTP 500" in text


def test_new_values_for_a_running_stream_now_or_with_apply():
    out = run(RUNS + """
running(); ANSWERS += ["Later", "Restart"]
edit("s1", lambda d: d.frame_size.setText("555"))
later = marked(), len(asked("stop", "start", "restart")), model("s1")["status"]
edit("s1", lambda d: d.frame_size.setText("777")); pump(.3)
say(later=later, now=[marked(), model("s1")["status"]], questions=ASKED,
    sent=[[what, [s["stream_id"] for s in (body["streams"] if what == "stop" else sum(body["streams"].values(), []))]] for _, what, body in asked("stop", "start", "restart")],
    size=[s["protocol_selection"]["frame_size"] for _, _, body in asked("start") for l in body["streams"].values() for s in l])
""", ONE + STATS + """
STREAMS["TG 0 - Port: ens1f0np0"].append(stream("s2", "other")); write_session()
""")
    assert out["later"] == [True, 0, "running"] and out["now"] == [False, "running"]
    assert out["questions"] == [["web_1 is running. Restart it now with the new values?",
                                 ["Restart", "Later"]]] * 2
    assert out["sent"] == [["stop", ["s1"]], ["start", ["s1"]]] and out["size"] == ["777"]


def test_the_question_itself():
    out = run("""
del w._ask; seen = []
def press(text):
    def todo(d):
        seen.append([d.text(), [b.text() for b in d.buttons()]])
        next(b for b in d.buttons() if b.text() == text).click() if text else QTest.keyClick(d, Qt.Key_Escape)
    got = []; dialog(lambda: got.append(w._ask("Move Stream", "Move it?", ["Move and start", "Move, do not start", "Cancel"])), todo); return got[0]
say(got=[press("Move and start"), press("Move, do not start"), press("Cancel"), press("")], seen=seen[0])
""")
    assert out["got"] == ["Move and start", "Move, do not start", "Cancel", "Cancel"]
    assert out["seen"][0] == "Move it?" and len(out["seen"][1]) == 3


def test_a_stream_is_sent_from_one_port_and_a_removed_port_can_stay():
    out = run("""
def two(d):
    d.port_input.setText("TG 0 - ens1f0np0, TG 0 - ens1f1np1"); return ok(d), BOXES[-1][2]
two = dialog(lambda: (select("s1"), w.edit_selected_stream()), two)[0]
gone = edit("s9", lambda d: d.frame_size.setText("555"))
say(two=two, gone=[gone, BOXES], state=list(state()), size=model("s9")["protocol_selection"]["frame_size"])
""", ONE + """
STREAMS["TG 1 - Port: gone0"] = [stream("s9", "old")]; write_session()
""")
    assert out["two"] == [False, "A stream is sent from one port only."]
    assert out["gone"] == [True, []] and out["size"] == "555"
    assert "TG 1 - gone0" in out["state"]


def test_a_name_that_is_taken_gets_a_number_in_edit_and_in_the_table():
    """The server stopped the first one when the second one started."""
    out = run("""
edit("s2", lambda d: d.stream_name.setText("web_1")); told = BOXES[:]; BOXES.clear()
T.item(row("s3"), 2).setText("web_1"); pump(.2); table = BOXES[:]; BOXES.clear()
T.item(row("s4"), 2).setText("web_1"); pump(.8)     # the table shows an edit after half a second
say(names={s["stream_id"]: [s["name"], s["protocol_selection"]["name"], T.item(row(s["stream_id"]), 2).text()] for s in everything()}, told=told, table=table, free=BOXES)
""", ONE + """
STREAMS["TG 0 - Port: ens1f0np0"] += [stream("s2", "b"), stream("s3", "c")]
STREAMS["TG 1 - Port: ens1f0np0"] = [stream("s4", "d")]; write_session()
""")
    assert {sid: set(names) for sid, names in out["names"].items()} == {
        "s1": {"web_1"}, "s2": {"web_2"}, "s3": {"web_3"}, "s4": {"web_1"}}
    assert out["free"] == [], "on another server the name is free"
    for boxes, name in ((out["told"], "web_2"), (out["table"], "web_3")):
        (_, title, text), = boxes
        assert title == "Stream name changed" and name in text


def test_paste_goes_to_every_selected_port_with_its_own_macs():
    """It got the name str1, lost its RX port, kept the old MACs and went to
    the first selected port only."""
    out = run("""
select("s1"); w.copy_selected_stream()
left("TG 0 - ens1f0np0", "TG 0 - ens1f1np1", "TG 0 - ens2f0np0", "TG 1 - ens1f0np0"); BOXES.clear()
w.paste_stream_to_interface(); pump(.2)
say(state=state(), chosen=chosen(), rows=len(T.selectionModel().selectedRows()), boxes=BOXES, ids=len({s["stream_id"] for s in everything()}))
""", ONE + "write_session()")
    assert out["state"] == {
        "TG 0 - ens1f0np0": [["web_1", "TG 0 - ens2f0np0", True, A(0), A(2)],
                             ["web_2", "TG 0 - ens2f0np0", True, A(0), A(2)]],
        "TG 0 - ens1f1np1": [["web_1", "TG 0 - ens2f0np0", True, A(1), A(2)]],
        "TG 0 - ens2f0np0": [["web_1", SAME, False, A(2), NONE]],
        "TG 1 - ens1f0np0": [["web_1", "TG 0 - ens2f0np0", False, B(0), A(2)]]}
    assert out["ids"] == 5 and out["rows"] == 4 and out["chosen"] == ["web_1"] * 3 + ["web_2"]
    (_, _, text), = out["boxes"]
    assert text.startswith("Pasted 4 stream(s) to TG 0 - ens1f0np0, TG 0 - ens1f1np1, ")
    assert "\n\nweb_1 on TG 0 - ens2f0np0: the RX port can not be used there. " in text
    assert "\n\nweb_1 on TG 1 - ens1f0np0: the RX port is on another server now, so the loss " in text


def test_paste_keeps_an_rx_port_on_another_server():
    """Add and Edit allow it, but a copy got 'Same as TX Port' and no MAC."""
    out = run("""
select("s1"); w.copy_selected_stream(); left("TG 0 - ens1f0np0", "TG 0 - ens1f1np1"); BOXES.clear()
w.paste_stream_to_interface(); pump(.2); say(state=state(), boxes=BOXES)
""", """
STREAMS["TG 0 - Port: ens1f0np0"] = [stream("s1", "web_1", "TG 1 - Port: ens2f0np0",
    src=mac(0, "ens1f0np0"), dst=mac(1, "ens2f0np0"))]; write_session()
""")
    assert out["state"] == {
        "TG 0 - ens1f0np0": [["web_1", "TG 1 - ens2f0np0", False, A(0), B(2)],
                             ["web_2", "TG 1 - ens2f0np0", False, A(0), B(2)]],
        "TG 0 - ens1f1np1": [["web_1", "TG 1 - ens2f0np0", False, A(1), B(2)]]}
    (_, _, text), = out["boxes"]
    assert text == "Pasted 2 stream(s) to TG 0 - ens1f0np0, TG 0 - ens1f1np1."


def test_paste_asks_for_the_ports_when_none_is_selected():
    out = run("""
select("s1"); w.copy_selected_stream(); left("TG 1"); BOXES.clear()
def ports(d):
    d.paste_button.click(); empty = BOXES[-1][2]
    d.port_input.setText("TG 1 - ens1f0np0, TG 1 - ens1f1np1"); title = d.windowTitle(); d.paste_button.click()
    return title, empty
say(got=dialog(w.paste_stream_to_interface, ports)[0], state=state())
w.paste_stream_to_interface; dialog(w.paste_stream_to_interface, lambda d: d.reject()); say(after=len(everything()))
""", ONE + "write_session()")
    assert out["got"] == ["Paste stream", "Choose the port that sends the stream."]
    assert set(out["state"]) == {"TG 0 - ens1f0np0", "TG 1 - ens1f0np0", "TG 1 - ens1f1np1"}
    assert out["after"] == 3


def test_flow_tracking_in_the_table_follows_the_rx_port():
    """Yes without an RX port gave a loss of 100 % that was none."""
    out = run("""
def flow(sid):
    box = T.cellWidget(row(sid), 15); return box.currentText(), box.isEnabled(), box.toolTip()
seen = [flow(s) for s in ("s1", "s2", "s3")]
select("s1", "s2", "s3"); w.start_stream(); pump(.2); w.apply_stream(); pump(.4)
say(seen=seen, sent={s["stream_id"]: [s["rx_port"], s["flow_tracking_enabled"]] for _, _, body in asked("start") for l in body["streams"].values() for s in l},
    again={s["stream_id"]: [s["rx_port"], s["flow_tracking_enabled"]] for _, _, body in asked("restart") for s in body["streams"]},
    kept=[[model(s)["rx_port"], model(s)["flow_tracking_enabled"]] for s in ("s1", "s2", "s3")])
""", ONE + """
STREAMS["TG 0 - Port: ens1f0np0"] += [stream("s2", "b", flow_tracking_enabled=True),
    stream("s3", "c", "TG 1 - Port: ens2f0np0", flow_tracking_enabled=True)]; write_session()
""")
    near, same, far = out["seen"]
    assert near == ["Yes", True, ""]
    assert same[:2] == far[:2] == ["No", False]
    assert "no RX port" in same[2] and "another server" in far[2]
    assert out["sent"] == {"s1": ["TG 0 - Port: ens2f0np0", True], "s2": [SAME, False],
                           "s3": [SAME, False]}
    assert out["again"] == out["sent"]
    assert out["kept"] == [["TG 0 - Port: ens2f0np0", True], [SAME, True],
                           ["TG 1 - Port: ens2f0np0", True]], "the user's choice stays"


def test_apply_that_the_server_refuses_leaves_the_streams_running():
    """It looks before it stops one, so this one still sends."""
    out = run(RUNS + """
running(); T.item(row("s1"), 8).setText("777"); BOXES.clear()
SERVERS[0].answers["/api/traffic/restart"] = (409, {"error": "", "restarted_streams": [], "refused_streams": [
    {"stream_id": "s1", "error": "there is no port ens2f0np0"}]})
w.apply_stream(); pump(.3); say(status=model("s1")["status"], marked=marked(), text=BOXES[-1][2])
""", ONE + STATS + "write_session()")
    assert out["status"] == "running" and out["marked"]
    assert "there is no port ens2f0np0" in out["text"] and "{" not in out["text"]


def test_a_port_is_found_on_its_own_server():
    from traffic_client.stream_logic import find_port_key
    zero, one, other = "TG 0 - Port: eth1", "TG 1 - Port: eth1", "TG 1 - Port: eth2"
    streams = {zero: [], one: [], other: []}
    assert find_port_key(streams, "TG 1 - eth1") == find_port_key(streams, one) == one
    assert find_port_key(streams, "TG 0 - eth2") is None
    assert find_port_key(streams, "eth2") == find_port_key(streams, "Port: eth2") == other
    assert find_port_key(streams, "eth1") is None, "two servers have it"
    assert find_port_key(streams, "") is None
    assert find_port_key({"TG 10 - Port: eth1": []}, "TG 1 - eth1") is None
