"""What the window tells about streams that DPDK sends or receives."""
import pytest

pytest.importorskip("PyQt5")
from tests.ui_streams import run  # noqa: E402

TABLE = """
SERVERS[1].answers["/api/streams/stats"] = {"active_streams": [dict({
    "stream_id": sid, "stream_name": sid, "interface": "ens1f0np0", "status": "Running",
    "tx_count": 5000, "rx_count": 4000, "tx_rate": 1000.0, "rx_rate": 900.0,
    "engine": "dpdk", "dpdk_enable": True}, **more) for sid, more in ROWS]}
"""
LOOK = """
S = w.stream_statistics_table
w.server_tree.itemWidget(w.server_tree.topLevelItem(1), 2).setChecked(True)
wait(lambda: S.rowCount() == len(ROWS)); pump(.3)
head = [S.horizontalHeaderItem(c).text() for c in range(S.columnCount())]
def cell(n, name):
    item = S.item(n, head.index(name)); return [item.text(), item.toolTip()]
say(cells=[{name: cell(n, name) for name in ("Engine", "Status", "RX Rate")}
           for n in range(S.rowCount())])
"""


def test_the_table_says_why_a_dpdk_stream_does_not_run():
    """It said "Stopped" only, and the reason was in the log of the server."""
    why = "tx_worker ended: mbuf_pool. There are not enough free hugepages."
    out = run(LOOK, f"""
ROWS = [("b1", dict(status="Stopped", last_error={why!r})), ("b2", {{}})]
""" + TABLE)
    bad, good = out["cells"]
    assert why in bad["Engine"][1] and "⚠" in bad["Engine"][0]
    assert bad["Status"] == ["Stopped", why]
    assert "⚠" not in good["Engine"][0] and good["Status"][1] == ""


def test_a_rate_that_nobody_knows_is_not_zero():
    out = run(LOOK, 'ROWS = [("b1", dict(rx_rate=None)), ("b2", dict(rx_rate=0.0))]' + TABLE)
    unknown, zero = [row["RX Rate"][0] for row in out["cells"]]
    assert unknown == "—" and zero.startswith("0")


START = """
T.selectRow(row("a1")); w.start_stream(); pump(.4)
say(boxes=[box[1:] for box in BOXES])
"""


def test_start_says_what_dpdk_leaves_out_and_who_counts():
    out = run(START, """
SERVERS[0].answers["/api/traffic/start"] = {"started_streams": [{
    "stream_id": "a1", "stream_name": "one", "actual_engine": "dpdk",
    "dpdk_leaves_out": ["TTL", "payload"], "rx_engine_requested": "dpdk",
    "rx_engine_actual": "scapy",
    "rx_engine_fallback_reason": "netgen doesn't know which card ens3f0 is"}]}
""")
    boxes = dict(out["boxes"])
    assert "one: TTL, payload" in boxes["DPDK leaves something out"]
    assert "Choose Scapy" in boxes["DPDK leaves something out"]
    receiver = boxes["DPDK RX fallback"]
    assert "one: netgen doesn't know which card ens3f0 is" in receiver
    assert "Setup DPDK" in receiver and "rx_pci_bdf" not in receiver


def test_an_older_server_says_nothing_of_it():
    out = run(START, """
SERVERS[0].answers["/api/traffic/start"] = {"started_streams": [{
    "stream_id": "a1", "stream_name": "one", "actual_engine": "dpdk"}]}
""")
    assert out["boxes"] == []


OLD_PROGRAMS = """
SERVERS[0].answers["/api/traffic/%s"] = {"%s": [{
    "stream_id": "a1", "stream_name": "one", "actual_engine": "dpdk",
    "dpdk_old_programs": ["tx_worker"]}]}
"""


def test_old_programs_are_told_once_for_each_server():
    out = run(START + "\nw.start_stream(); pump(.4); say(again=[box[1:] for box in BOXES])",
              OLD_PROGRAMS % ("start", "started_streams"))
    (title, text), = out["boxes"]
    assert title == "Older DPDK programs"
    assert "TG 0" in text and "press Rebuild DPDK" in text
    assert out["again"] == out["boxes"]


APPLY = """
SERVERS[0].answers["/api/traffic/restart"] = ANSWER
s = model("a1"); s["status"] = "running"
s.update(stream_duration_mode="Seconds", stream_duration_seconds="5")
T.selectRow(row("a1")); w.apply_stream(); pump(.6)
timers = getattr(w, "_stop_timers", {})
say(boxes=[box[1:] for box in BOXES], seconds=[t.interval() / 1000 for t in timers.values()],
    asked=sent("restart"))
"""


def restarted(**more):
    return {"restarted_streams": [{"stream_id": "a1", "stream_name": "one",
                                   "interface": "ens1f0np0", **more}]}


def test_apply_says_what_start_says():
    """A stream that Apply restarts can get another receiver, or lose what DPDK
    can't send. Only Start told it."""
    out = run(APPLY, f"""
ANSWER = {restarted(actual_engine="dpdk", dpdk_leaves_out=["TTL"], rx_engine_requested="dpdk",
                    rx_engine_actual="scapy", rx_engine_fallback_reason="it is IPv6")!r}
""")
    assert out["asked"] == [[0, ["a1"]]]
    boxes = dict(out["boxes"])
    assert "one: TTL" in boxes["DPDK leaves something out"]
    assert "one: it is IPv6" in boxes["DPDK RX fallback"]


@pytest.mark.parametrize("engine, seconds", [("dpdk", 20), ("scapy", 5), (None, 5)])
def test_the_client_does_not_end_a_dpdk_stream_too_early(engine, seconds):
    """Its time begins when the port has a link, a few seconds after the start.
    The client stopped it before all packets were out."""
    more = {"actual_engine": engine} if engine else {}
    applied = run(APPLY, f"ANSWER = {restarted(**more)!r}")
    assert applied["seconds"] == [seconds] and applied["boxes"] == []
    begun = run("""
model("a1").update(stream_duration_mode="Seconds", stream_duration_seconds="5")
T.selectRow(row("a1")); w.start_stream(); pump(.4)
say(seconds=[t.interval() / 1000 for t in w._stop_timers.values()])
""", f"""
SERVERS[0].answers["/api/traffic/start"] = {{"started_streams": {restarted(**more)["restarted_streams"]!r}}}
""")
    assert begun["seconds"] == [seconds]


@pytest.mark.parametrize("engine, text", [
    ("dpdk", "A lower rate or longer frames help."), ("scapy", "The DPDK receiver is faster.")])
def test_a_receiver_that_is_too_slow_is_not_told_to_be_itself(engine, text):
    from traffic_client.statistics_section import StreamLoss
    loss = StreamLoss()
    said = loss.read({"status": "Stopped", "tx_count": 1000, "rx_count": 900, "rx_engine": engine,
                      "rx_too_slow": True}, 1000, 900)
    assert text in said[2] and "Fewer may be lost" in said[2]
