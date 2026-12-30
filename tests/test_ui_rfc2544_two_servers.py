"""The RFC 2544 window with a receiving port on another server."""
import pytest

pytest.importorskip("PyQt5")
from tests.test_ui_menus_actions import TWO, client     # noqa: E402

OPEN = """
from widgets.rfc2544_dialog import Rfc2544Dialog
MADE = []
Rfc2544Dialog.exec_ = lambda d: MADE.append(d)
def window(tx="ens1f0np0", rx="TG 1 - enp160s0f0np0"):
    select(0); w.show_rfc2544_dialog(); d = MADE[-1]
    d.tx_iface_field.setText(tx); d.rx_iface_field.setText(rx)
    return d
def bodies(path, server=0):
    return [a[2] for a in asked(path, server)]
SERVERS[1].answers["/api/receive/ticket"] = {"ticket": "t1", "at": "192.0.2.7:5050"}
SERVERS[0].answers["/api/rfc2544/start"] = lambda _r: {"ok": True, "rx_elsewhere": True}
SERVERS[0].answers["/api/rfc2544/progress"] = {"running": True}
"""


def test_it_offers_the_ports_of_all_servers_and_sends_the_ticket():
    out = client("""
d = window()
say(tx=[a.text() for a in d.tx_iface_field.ports_menu.actions()],
    rx=[a.text() for a in d.rx_iface_field.ports_menu.actions()])
d.rx_iface_field.ports_menu.actions()[3].trigger(); say(chosen=d.rx_iface_field.text())
d._on_start(); wait(lambda: bodies("/api/rfc2544/start")); pump(.3)
say(body=bodies("/api/rfc2544/start")[0], url=SERVERS[1].url, boxes=BOXES, stop=d.stop_btn.isEnabled())
""", TWO + OPEN)
    assert out["tx"] == ["ens1f0np0", "enp160s0f0np0"]
    assert out["rx"] == ["ens1f0np0", "enp160s0f0np0", "TG 1 - ens1f0np0", "TG 1 - enp160s0f0np0"]
    assert out["chosen"] == "TG 1 - enp160s0f0np0" and out["boxes"] == [] and out["stop"]
    assert out["body"]["tx_iface"] == "ens1f0np0"
    assert out["body"]["rx_elsewhere"] == {
        "url": out["url"], "ticket": "t1", "at": "192.0.2.7:5050", "interface": "enp160s0f0np0", "name": "TG 1"}


@pytest.mark.parametrize("tx, rx, says", [
    ("ens1f0np0", "", "enter the port that receives"),
    ("ens1f0np0", "ens1f0np0", "does not get back"),
    ("ens1f0np0", "TG 0 - ens1f0np0", "does not get back"),
    ("TG 1 - ens1f0np0", "enp160s0f0np0", "select that one before")])
def test_ports_that_measure_nothing(tx, rx, says):
    out = client(f"""
d = window({tx!r}, {rx!r}); d._on_start(); pump(.3)
say(boxes=BOXES, asked=asked("/api/rfc2544/start"))
""", TWO + OPEN)
    assert says in out["boxes"][0][2] and out["asked"] == []


def test_the_server_that_receives_must_be_able_to_count():
    out = client("""
SERVERS[1].answers["/api/receive/ticket"] = lambda _r: (404, {})
d = window(); d._on_start(); pump(.3); say(older=BOXES[-1][2])
d.latency_checkbox.setChecked(True); d._on_start(); pump(.3); say(clocks=BOXES[-1][2])
d.latency_checkbox.setChecked(False)
SERVERS[1].answers["/api/receive/ticket"] = {"ticket": "t1"}
say(asked=asked("/api/rfc2544/start"))
SERVERS[0].answers.update({"/api/rfc2544/start": {"ok": True}, "/api/rfc2544/stop": {"ok": True}})
d._on_start(); wait(lambda: asked("/api/rfc2544/stop")); pump(.2)
say(old=BOXES[-1][2], stopped=len(asked("/api/rfc2544/stop")), again=d.start_btn.isEnabled())
""", TWO + OPEN)
    assert "older netgen" in out["older"] and "two clocks" in out["clocks"].lower()
    assert out["asked"] == [] and out["stopped"] == 1 and out["again"]
    assert "older netgen" in out["old"]


def test_it_says_how_many_trials_were_done_again():
    out = client("""
row = {"max_no_drop_pps": 1000, "max_no_drop_gbps": 1, "pct_of_line_rate": 1}
import json; d = window(); d._on_poll_response(200, "", json.dumps({"running": True, "progress": [
    {**row, "frame_size": 64, "attempts": [{"repeated": True}, {"repeated": True}, {}]},
    {**row, "frame_size": 128, "attempts": [{}, {}]}]}))
say(cells=[d.results_table.item(r, 4).text() for r in (0, 1)], tips=[d.results_table.item(r, 4).toolTip() for r in (0, 1)])
""", TWO + OPEN)
    assert out["cells"] == ["3", "2"] and out["tips"][1] == ""
    assert out["tips"][0].startswith("2 of them were done again")


def test_a_destination_that_does_not_answer_a_ping():
    """It said "Unknown error", and the test could not be started at all."""
    out = client("""
def answer(request):
    if request.body.get("confirm_unreachable"): return {"ok": True}
    return 409, {"ok": False, "warning": "destination_unreachable", "message": "ping failed"}
SERVERS[0].answers["/api/rfc2544/start"] = answer
d = window(rx="enp160s0f0np0"); d._on_start(); wait(lambda: len(asked("/api/rfc2544/start")) == 2); pump(.2)
say(boxes=BOXES, sent=[bool(b.get("confirm_unreachable")) for b in bodies("/api/rfc2544/start")],
    stop=d.stop_btn.isEnabled())
""", TWO + OPEN)
    (kind, _title, text), = out["boxes"]
    assert kind == "question" and "does not answer a ping" in text
    assert out["sent"] == [False, True] and out["stop"]


def test_the_table_says_when_netgen_was_the_limit():
    out = client("""
row = lambda size, diagnosis: {"frame_size": size, "max_no_drop_pps": 9000, "max_no_drop_gbps": 1.0,
                               "pct_of_line_rate": 5.0, "attempts": [{}, {}], "diagnosis": diagnosis}
SERVERS[0].answers["/api/rfc2544/progress"] = {"running": False, "progress": [
    row(64, "receiver_limited"), row(128, None)]}
d = window(); d._on_start(); wait(lambda: "Done" in d.status_label.text())
T = d.results_table
say(cells=[T.item(r, 1).text() for r in (0, 1)], tips=[T.item(r, 1).toolTip() for r in (0, 1)],
    status=d.status_label.text())
""", TWO + OPEN)
    assert out["cells"] == ["⚠ 9,000", "9,000"]
    assert "The receiver was the limit" in out["tips"][0] and not out["tips"][1]
    assert out["status"].endswith("⚠ 1 limited by netgen: see their tooltip")


def test_a_limited_rate_fits_into_its_column():
    """The columns shared the width evenly, and "⚠ 119,047,619" was "⚠ …"."""
    out = client("""
row = lambda size, pps: {"frame_size": size, "max_no_drop_pps": pps, "max_no_drop_gbps": 1.0,
                         "pct_of_line_rate": 5.0, "attempts": [{}], "diagnosis": "receiver_limited"}
SERVERS[0].answers["/api/rfc2544/progress"] = {"running": False, "progress": [row(64, 1190476190)]}
d = window(); d.show(); d._on_start(); wait(lambda: "Done" in d.status_label.text()); pump(.2)
T = d.results_table; head = T.horizontalHeader()
say(needs=T.fontMetrics().horizontalAdvance(T.item(0, 1).text()), has=T.columnWidth(1), text=T.item(0, 1).text(),
    all=sum(T.columnWidth(c) for c in range(T.columnCount())), room=T.viewport().width(),
    titles=[head.sectionSizeHint(c) <= T.columnWidth(c) for c in range(T.columnCount())])
""", TWO + OPEN)
    assert out["text"] == "⚠ 1,190,476,190" and out["has"] >= out["needs"]
    assert out["all"] <= out["room"] + 2 and all(out["titles"])


RUNS = """
RUN = {"on": False, "stops": 0}
PARAMS = {"tx_iface": "ens9", "rx_iface": "ens8", "duration_per_step": 7, "dpdk_enable": False, "ip_dst": "192.0.2.9"}
def progress(_r): return {"running": RUN["on"], "params": PARAMS, "progress": [], "current_step": {"frame_size": 64, "phase": "x"}}
def stop(_r): RUN["on"] = False; RUN["stops"] += 1; return {"ok": True}
def start(_r):
    if RUN["on"]: return 409, {"ok": False, "error": "RFC 2544 test already running"}
    RUN["on"] = True; time.sleep(.4); return {"ok": True}
SERVERS[0].answers.update({"/api/rfc2544/progress": progress, "/api/rfc2544/stop": stop, "/api/rfc2544/start": start})
"""


def test_a_test_that_runs_already_is_shown_and_goes_on_when_the_window_closes():
    """Closing the window always stopped the test on the server, also that of
    somebody else, and without a question."""
    out = client("""
d = window(rx="enp160s0f0np0"); pump(.4); d.accept(); pump(.3); say(quiet=[RUN["stops"], BOXES])
RUN["on"] = True
select(0); w.show_rfc2544_dialog(); d = MADE[-1]; wait(lambda: "Testing" in d.status_label.text())
say(shown=[d.tx_iface_field.text(), d.rx_iface_field.text(), d.duration_spin.value(), d.dpdk_checkbox.isChecked(),
           d.start_btn.isEnabled(), d.stop_btn.isEnabled(), d.status_label.text()])
d.accept(); pump(.3); say(left=[RUN["stops"], RUN["on"], BOXES])
select(0); w.show_rfc2544_dialog(); d = MADE[-1]; wait(d.stop_btn.isEnabled); d.stop_btn.click()
wait(lambda: d.start_btn.isEnabled()); say(stopped=[RUN["stops"], RUN["on"]])
""", TWO + OPEN + RUNS)
    assert out["quiet"] == [0, []]
    assert out["shown"] == ["ens9", "ens8", 7, False, False, True, "Started before: Testing 64B — x"]
    assert out["left"] == [0, True, []] and out["stopped"] == [1, False]


def test_a_start_that_is_answered_after_the_window_closed():
    """The test ran on, and no window could show or stop it."""
    out = client("""
d = window(rx="enp160s0f0np0"); d._on_start(); pump(.1); d.accept(); say(early=RUN["stops"])
wait(lambda: RUN["stops"]); pump(.2); say(late=[RUN["stops"], RUN["on"], BOXES])
RUN["on"] = True
d = window(rx="enp160s0f0np0"); d.look_for_a_test = lambda real=d.look_for_a_test: (say(looked=True), real())
RUN["on"] = True; d._starting = False; d._on_start_response(409, "", '{"ok": false, "error": "already running"}')
wait(lambda: d.stop_btn.isEnabled()); say(refused=[BOXES[-1][1], d.stop_btn.isEnabled()])
""", TWO + OPEN + RUNS)
    assert out["early"] == 0 and out["late"] == [1, False, []]
    assert out["looked"] and out["refused"] == ["Start refused", True]


def test_a_stop_that_is_refused_says_why_and_can_be_tried_again():
    """The button stayed off, and nothing was said."""
    out = client("""
d = window(rx="enp160s0f0np0"); RUN["on"] = True; d.look_for_a_test(); wait(d.stop_btn.isEnabled)
SERVERS[0].answers["/api/rfc2544/stop"] = (403, {"ok": False, "code": "insufficient_role", "error": "Your login may not do this."})
d.stop_btn.click(); off = d.stop_btn.isEnabled(); wait(lambda: BOXES)
say(refused=[off, BOXES[-1][1:], d.stop_btn.isEnabled()])
SERVERS[0].answers["/api/rfc2544/stop"] = stop
d.stop_btn.click(); wait(d.start_btn.isEnabled); say(ended=d.status_label.text())
RUN["on"] = True; d.look_for_a_test(); wait(d.stop_btn.isEnabled); RUN["on"] = False
wait(d.start_btn.isEnabled); say(by_itself=d.status_label.text())
""", TWO + OPEN + RUNS)
    assert out["refused"] == [False, ["Not Stopped", "The test still runs. Your login may not do this."], True]
    assert out["ended"].startswith("Stopped — 0/7") and out["by_itself"].startswith("Done — 0/7")
