"""The client and a stream that another server receives: it gets the ticket for
the server that sends, and shows the ports of both servers as one pair."""
import pytest

pytest.importorskip("PyQt5")
from tests import ui_streams  # noqa: E402

FAR = """
def far(sid, **more):
    return stream(sid, sid, rx_port="TG 1 - Port: ens2f0np0", flow_tracking_enabled=True, **more)
STREAMS["TG 0 - Port: ens1f0np0"] = [far("a1"), far("a2"), far("a3", engine="rdma", ps={"engine": "rdma"})]
TICKETS = []
def ticket(request):
    TICKETS.append(1)
    return {"ticket": f"T{len(TICKETS)}", "at": "192.0.2.2:5050"}
SERVERS[1].answers["/api/receive/ticket"] = ticket
write_session()
"""


def run(code, more="", rows=6):
    return ui_streams.run(code, FAR + more, rows=rows)


GOT = """
def got(what):
    streams = [body["streams"] for s in SERVERS for _, path, body in s.asked if path == "/api/traffic/" + what][-1]
    streams = [x for l in streams.values() for x in l] if isinstance(streams, dict) else streams
    return {x["stream_id"]: x.get("rx_elsewhere") for x in streams}
def select(*ids):
    T.clearSelection()
    for sid in ids: T.selectRow(row(sid)) if len(ids) == 1 else [T.item(row(sid), c).setSelected(True) for c in range(T.columnCount()) if T.item(row(sid), c)]
"""


def test_the_sender_gets_a_ticket_of_the_receiver():
    out = run(GOT + """
select("a1", "a2", "a3"); w.start_stream(); pump(.3)
say(start=got("start"), tickets=len(TICKETS), url=SERVERS[1].url)
w.apply_stream(); pump(.4)
say(again=got("restart"), now=len(TICKETS))
""")
    there = {"url": out["url"], "ticket": "T1", "at": "192.0.2.2:5050", "interface": "ens2f0np0", "name": "TG 1"}
    assert out["start"] == {"a1": there, "a2": there, "a3": None}, "RDMA measures itself"
    assert out["tickets"] == 1, "one for all of them"
    assert set(out["again"]) == {"a1", "a2", "a3"} and out["now"] == 2
    assert out["again"]["a1"] == dict(there, ticket="T2"), "that server may have been restarted"


@pytest.mark.parametrize("answer,why", [
    ('(404, {})', "TG 1 runs an older netgen that can't count for another server. Upgrade it"),
    ('(403, {"error": "insufficient role"})', "TG 1 refuses it (HTTP 403)"),
    ('{"ok": True}', "TG 1 refuses it (HTTP 200)"),
])
def test_the_user_reads_why_the_loss_is_not_measured(answer, why):
    out = run(GOT + """
select("a1", "a2"); w.start_stream(); pump(.3)
say(start=got("start"), boxes=BOXES)
""", f"""
SERVERS[1].answers["/api/receive/ticket"] = {answer}
SERVERS[0].answers["/api/traffic/start"] = lambda request: {{"started_streams": [
    dict(stream_id=s["stream_id"], stream_name=s["name"], status="started", actual_engine="scapy",
         loss_not_measured=s["rx_elsewhere"]["not_counted"]) for l in request.body["streams"].values() for s in l]}}
""")
    assert out["start"] == {"a1": {"not_counted": why}, "a2": {"not_counted": why}}
    (_, title, text), = [box for box in out["boxes"] if box[1] == "Loss not measured"]
    assert f"\u2022 a1: {why}\n\u2022 a2: {why}" in text


def test_the_ports_of_both_servers_show_the_loss():
    """Each server came on its own: the port that sends had lost nothing, or
    all that the other one had received since it booted."""
    out = run("""
S = w.statistics_table
def lost():
    head = [S.horizontalHeaderItem(c).text() for c in range(S.columnCount())]
    return {h: [S.item(r, c).text() for r in (6, 10, 11)] for c, h in enumerate(head) if S.item(11, c)}
pump(3); say(before=lost())
tx[0] += 1000; rx[0] += 990; running[0] = True
def shows():
    now = lost(); return [now.get("TG 0 - ens1f0np0"), now.get("TG 1 - ens2f0np0")]
wait(lambda: shows()[1] and shows()[1][1] == "10"); pump(2.3)
say(runs=lost())
running[0] = False; pump(4.5); say(stopped=lost())
""", """
tx, rx, running = [900000], [40], [False]
SERVERS[0].answers["/api/interfaces"] = lambda _r: [port("ens1f0np0", tx=tx[0], rx=7000), port("ens2f0np0", tx=1, rx=9)]
SERVERS[1].answers["/api/interfaces"] = lambda _r: [port("ens1f0np0", tx=5, rx=6), port("ens2f0np0", tx=5000, rx=rx[0])]
SERVERS[0].answers["/api/streams/stats"] = lambda _r: {"active_streams": [{
    "stream_id": "a1", "stream_name": "a1", "interface": "ens1f0np0", "rx_interface": "ens2f0np0 on TG 1",
    "status": "Running", "tx_count": 1000, "rx_count": 990, "tx_rate": 500.0, "rx_rate": 495.0,
    "flow_tracking_enabled": True}] if running[0] else []}
SERVERS[1].answers["/api/streams/stats"] = {"active_streams": []}
""")
    none = ["\u2014", "\u2014"]
    assert out["before"] and {tuple(one[1:]) for one in out["before"].values()} == {tuple(none)}
    for when in ("runs", "stopped"):
        pair = [out[when][name][1:] for name in ("TG 0 - ens1f0np0", "TG 1 - ens2f0np0")]
        assert pair == [["10", "1.00%"]] * 2, (when, out[when])
        # The port of the same name on the sending server has nothing to do with it.
        assert out[when]["TG 0 - ens2f0np0"][1:] == out[when]["TG 1 - ens1f0np0"][1:] == none
    assert out["runs"]["TG 1 - ens2f0np0"][0].startswith("495"), out["runs"]
