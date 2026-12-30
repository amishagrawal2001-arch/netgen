"""Clear Stats and Export CSV of the statistics tables."""
import pytest

pytest.importorskip("PyQt5")
from tests import ui_streams  # noqa: E402
from tests.ui_streams import LIVE  # noqa: E402


def run(code, more=""):
    """The tests tick the servers whose statistics they want."""
    return ui_streams.run(code, ui_streams.UNTICKED + more)


def test_clear_stats_counts_the_streams_from_zero():
    out = run("""
SERVERS[1].answers["/api/streams/stats"] = live("b1")
S = w.stream_statistics_table
def count():
    return int(S.item(0, 3).text().replace(",", "")) if S.rowCount() else -1
w.server_tree.itemWidget(w.server_tree.topLevelItem(1), 2).setChecked(True)
say(before=wait(lambda: count() > 10000), was=count())
w.clear_cached_statistics()
pump(4.5); say(after=count())
""", LIVE)
    assert out["before"]
    assert 0 < out["after"] < out["was"] / 2


def test_the_csv_names_the_rows_of_interface_statistics():
    out = run("""
import csv, io
w.server_tree.itemWidget(w.server_tree.topLevelItem(1), 2).setChecked(True)
wait(lambda: w.statistics_table.columnCount())
def dump(table):
    f = io.StringIO()
    w._dump_table_to_csv(csv.writer(f), "x", table)
    return list(csv.reader(io.StringIO(f.getvalue())))[1:]
say(ifaces=dump(w.statistics_table), cols=w.statistics_table.columnCount(),
    streams=dump(w.stream_table)[:2])
""")
    head, *body = out["ifaces"]
    assert head[0] == "" and len(head) == out["cols"] + 1
    assert [r[0] for r in body][1:4] == ["Sent Frames", "Received Frames",
                                         "Sent Bytes"]
    assert all(len(r) == len(head) for r in body)
    assert out["streams"][0][1] == "Interface"
    assert len(out["streams"][0]) == len(out["streams"][1])


COUNTS = """
S = w.stream_statistics_table
now = dict(n=10000)
def stats(request):
    n = now["n"]
    return {"active_streams": [{
        "stream_id": "b1", "stream_name": "one", "interface": "ens1f0np0",
        "status": "running", "tx_count": n, "rx_count": n, "tx_rate": 0.0,
        "rx_rate": 0.0}]}
SERVERS[1].answers["/api/streams/stats"] = stats
def shown():
    return [S.item(0, c).text() for c in (3, 4)] if S.rowCount() else []
def shows(count):
    return wait(lambda: shown() == [count] * 2)
w.server_tree.itemWidget(w.server_tree.topLevelItem(1), 2).setChecked(True)
say(first=shows("10,000"))
w.clear_cached_statistics()
say(cleared=shows("0"))
"""


def test_a_stream_that_starts_again_after_clear_stats_shows_all_packets():
    """What it sent before the first poll was taken off for good."""
    out = run(COUNTS + """
now["n"] = 10400; say(more=shows("400"))
now["n"] = 5000; say(again=shows("5,000"))
now["n"] = 12000; say(later=shows("12,000"))
w.clear_cached_statistics(); say(cleared2=shows("0"))
T.selectRow(row("b1")); w.start_stream(); now["n"] = 50000
say(long=shows("50,000"))
w.clear_cached_statistics(); say(cleared3=shows("0"))
w.start_all_streams(); now["n"] = 90000; say(all=shows("90,000"))
SERVERS[1].answers["/api/traffic/start"] = {"started_streams": []}
w.clear_cached_statistics(); say(cleared4=shows("0"))
T.selectRow(row("b1")); w.start_stream()       # it was running already
now["n"] = 90500; say(running=shows("500"))
""")
    for step in ("first", "cleared", "more", "again", "later", "cleared2",
                 "long", "cleared3", "all", "cleared4", "running"):
        assert out[step], step


def test_a_late_answer_does_not_undo_clear_stats():
    """Two polls ask for the counts, and the older answer can come last."""
    out = run(COUNTS + """
old = dict(w._last_stream_stats["b1"], tx_count=9000, rx_count=9000)
old["_asked_at"] -= 1
for t in (w.timer, w.stream_stats_timer): t.stop()
pump(.3); w.update_stream_statistics_table([old]); say(late=shown())
now["n"] = 10700; w.poll_stream_stats(); say(next=shows("700"), now=shown())
""")
    assert out["cleared"] and out["late"] == ["0", "0"]
    assert out["next"], out["now"]


def test_a_stream_that_nothing_counts_shows_no_zero():
    """"RX 0" with a warning, for a stream that arrived on another server."""
    out = run("""
S = w.stream_statistics_table
said = {"stream_id": "b1", "stream_name": "one", "interface": "ens1f0np0", "status": "running",
        "tx_count": 5000, "rx_count": 0, "tx_rate": 1000.0, "rx_rate": 0.0, "flow_tracking_enabled": False,
        "wire_delivery_warning": {"summary": "Flow Tracking is DISABLED"}}
SERVERS[1].answers["/api/streams/stats"] = lambda _request: {"active_streams": [dict(said)]}
def shown():
    return [(S.item(0, c).text(), S.item(0, c).toolTip()) for c in (4, 6, 8)] if S.rowCount() else []
def shows(what):
    return wait(lambda: shown() and what in shown()[0][1]) and shown()
one = w.streams["TG 1 - Port: ens1f0np0"][0]
w.server_tree.itemWidget(w.server_tree.topLevelItem(1), 2).setChecked(True)
say(no_port=shows("no RX port"))
for place in (one, one.setdefault("protocol_selection", {})): place["rx_port"] = "TG 0 - ens2f0np0"
one["flow_tracking_enabled"] = True
say(old=shows("TG 1 runs an older netgen"))
said["loss_not_measured"] = "TG 0 can't be reached"
say(far=shows("Loss is not measured: TG 0 can't be reached."))
del said["loss_not_measured"]; one["flow_tracking_enabled"] = False
for place in (one, one["protocol_selection"]): place["rx_port"] = "TG 1 - ens2f0np0"
say(off=shows("Flow Tracking"))
said["flow_tracking_enabled"] = True
say(counted=wait(lambda: shown() and shown()[0][0] == "\u26a0 0"))
""")
    for case in ("no_port", "old", "far", "off"):
        assert out[case] and [text for text, _tip in out[case]] == ["\u2014"] * 3, case
    assert out["counted"]


LOSS = """
tx, rx, running = [900000], [40], [True]
def ports_now(_request):
    return [port("ens1f0np0", tx=tx[0], rx=7000),
            port("ens2f0np0", tx=5000, rx=rx[0]),
            port("ens3f0np0", tx=80000, rx=100)]
def stats(_request):
    if running[0] is None:
        return 500, {"error": "busy"}
    return {"active_streams": [{
        "stream_id": "b1", "stream_name": "one", "interface": "ens1f0np0",
        "rx_interface": "ens2f0np0", "status": "Running", "tx_count": 1,
        "rx_count": 1, "tx_rate": 0.0, "rx_rate": 0.0}] if running[0] else []}
SERVERS[1].answers["/api/interfaces"] = ports_now
SERVERS[1].answers["/api/streams/stats"] = stats
S = w.statistics_table
def lost():
    return [[S.item(r, c).text() for r in (10, 11)]
            for c in range(S.columnCount()) if S.item(11, c)]
NONE = ["\\u2014", "\\u2014"]
def shows(*pair):
    '''Both ports of the stream show it, also after one more poll.'''
    wanted = [list(pair) or NONE] * 2 + [NONE]
    seen = wait(lambda: lost() == wanted)
    pump(2.3)
    return "ok" if seen and lost() == wanted else lost()
w.server_tree.itemWidget(w.server_tree.topLevelItem(1), 2).setChecked(True)
"""


def test_packets_lost_is_about_the_streams():
    """A port without a stream showed all that it had sent since the server
    booted as lost, and so did the port of a stream that had stopped."""
    out = run(LOSS + """
running[0] = False
say(none=shows())
tx[0] += 1000; rx[0] += 990; running[0] = True
say(runs=shows("10", "1.00%"))
running[0] = None
say(server_busy=shows("10", "1.00%"))
running[0] = False
say(stopped=shows("10", "1.00%"))
tx[0] += 500; rx[0] += 400; running[0] = True
say(again=shows("100", "20.00%"))
""")
    out.pop("stderr")
    assert [v for v in out.values() if v != "ok"] == [], out


def test_packets_lost_of_a_stream_that_runs_when_the_client_starts():
    out = run(LOSS + """
say(first=shows())
tx[0] += 1000; rx[0] += 750
say(later=shows("250", "25.00%"))
w.clear_cached_statistics()
tx[0] += 100; rx[0] += 100
say(cleared=shows("0", "0.00%"))
""")
    out.pop("stderr")
    assert [v for v in out.values() if v != "ok"] == [], out


def test_a_stream_of_another_client_does_not_blink():
    """One of the two polls brought its row, the other took it away."""
    out = ui_streams.run("""
SERVERS[1].answers["/api/streams/stats"] = live("b1", "other")
S = w.stream_statistics_table
def ids():
    return sorted(S.item(r, 0).text() for r in range(S.rowCount()))
say(first=wait(lambda: len(ids()) == 2)); seen = []
show = w.update_stream_statistics_table
w.update_stream_statistics_table = lambda what: (show(what), seen.append(ids()))
pump(5)
say(seen=seen)
pick((1, 0)); T.selectRow(row("b1")); w.remove_selected_stream(); pump(5)
say(gone=ids(), left=[s["stream_id"] for l in w.streams.values() for s in l])
""", LIVE)
    assert out["first"] and len(out["seen"]) >= 4
    assert all(ids == ["b1", "other"] for ids in out["seen"]), out["seen"]
    assert "b1" not in out["left"] and out["gone"] == ["other"]


def test_a_removed_stream_does_not_come_back():
    """The server lists a stream for 5 minutes after its end."""
    out = ui_streams.run("""
import traffic_client.statistics_section as section
late = [0]
class Clock:
    monotonic = staticmethod(lambda real=section._time.monotonic: real() + late[0])
    def __getattr__(self, name, real=section._time): return getattr(real, name)
section._time = Clock()
def answer(status):
    a = live("b1"); keep = a if callable(a) else (lambda request: a)
    def said(request):
        rows = json.loads(json.dumps(keep(request)))
        for r in rows["active_streams"]: r["status"] = status
        return rows
    SERVERS[1].answers["/api/streams/stats"] = said
S = w.stream_statistics_table
def rows():
    return [(S.item(r, 0).text(), S.item(r, 11).text()) for r in range(S.rowCount())]
answer("Running"); wait(rows); before = rows()
pick((1, 0)); T.selectRow(row("b1")); w.remove_selected_stream()
answer("Stopped"); pump(3); late[0] = 60; pump(3); after = rows()
answer("Running"); wait(rows); say(before=before, after=after, again=rows())
""", LIVE)
    assert out["before"] == [["b1", "Running"]]
    assert out["after"] == []
    assert out["again"] == [["b1", "Running"]], "another client started it"


def test_packets_on_their_way_are_not_lost():
    """The receiver counts a little later than the sender: one of two polls
    showed 15 % loss on a cable that loses nothing, and that value stayed
    when the stream had ended."""
    out = run("""
S = w.stream_statistics_table
def loss(status, tx, rx, tx_rate, rx_rate):
    w.update_stream_statistics_table([{
        "stream_id": "x", "stream_name": "x", "interface": "ens1f0np0",
        "status": status, "tx_count": tx, "rx_count": rx, "tx_rate": tx_rate,
        "rx_rate": rx_rate, "flow_tracking_enabled": True}])
    return S.item(0, 10).text()
w.poll_stream_stats = w.fetch_and_update_statistics = lambda *a, **k: None; pump(1.5)
say(late=loss("Running", 3000, 2912, 226.0, 192.8), gone=loss("Running", 3600, 2912, 300.0, 0.0),
    part=loss("Running", 4200, 3200, 300.0, 150.0), end=loss("Stopped", 4200, 3200, 0.0, 0.0))
loss("Running", 100, 100, 300.0, 300.0)     # started again
say(late2=loss("Running", 3000, 2000, 300.0, 200.0), all=loss("Stopped", 3000, 3000, 0.0, 0.0))
""")
    assert out["late"] == "—" and out["gone"] == "100.00%"
    assert 0 < float(out["part"].rstrip("%")) < 100
    assert out["end"] == "23.81%", "as the two counts say"
    assert out["all"] == "0.00%"


def test_empty_statistics_say_what_to_do():
    out = run("""
def hint(table):
    return [l.text() for l in table.viewport().findChildren(QLabel)
            if l.isVisibleTo(table)]
tables = w.statistics_table, w.stream_statistics_table
say(before=[hint(t) for t in tables])
SERVERS[1].answers["/api/streams/stats"] = live("b1")
w.server_tree.setCurrentItem(w.server_tree.topLevelItem(1))
wait(lambda: tables[0].columnCount() and tables[1].rowCount())
say(after=[hint(t) for t in tables])
""", LIVE)
    ports, streams = out["before"]
    assert "Click a server" in ports[0] and "No stream is running" in streams[0]
    assert out["after"] == [[], []]


def test_a_port_goes_on_counting_when_its_streams_stop_and_start():
    """With one stream stopped its frames left "Sent Frames"; with both
    stopped they came back, with those of runs from before the client."""
    out = run("""
streams = {}
def set_to(**what):
    streams.clear()
    streams.update({sid: dict(status=s, tx=t) for sid, (s, t) in what.items()})
def stats(_request):
    return {"active_streams": [{
        "stream_id": sid, "stream_name": sid, "interface": "ens1f0np0",
        "rx_interface": "ens2f0np0", "status": s["status"], "tx_count": s["tx"],
        "rx_count": s["tx"], "tx_rate": 0.0, "rx_rate": 0.0,
        "frame_size": 100} for sid, s in streams.items()]}
SERVERS[1].answers["/api/streams/stats"] = stats
S = w.statistics_table
def port():
    return ([S.item(1, 0).text(), S.item(3, 0).text(), S.item(2, 1).text()]
            if S.columnCount() and S.item(3, 1) else [])
def shows(frames, size):
    wanted = [frames, size, frames]
    seen = wait(lambda: port() == wanted); pump(2.3)
    return "ok" if seen and port() == wanted else port()
set_to(old=("Stopped", 900))
w.server_tree.itemWidget(w.server_tree.topLevelItem(1), 2).setChecked(True)
say(before=shows("0", "0 B"))
set_to(b1=("Running", 100), b2=("Running", 50)); say(both=shows("150", "15.00 KB"))
set_to(b1=("Running", 200)); say(one=shows("250", "25.00 KB"))
set_to(old=("Stopped", 900), b1=("Stopped", 300), b2=("Stopped", 60))
say(none=shows("360", "36.00 KB"))
set_to(b1=("Running", 500)); say(again=shows("860", "86.00 KB"))
""")
    out.pop("stderr")
    assert [v for v in out.values() if v != "ok"] == [], out


def test_clear_stats_also_clears_a_server_that_is_not_shown():
    out = run("""
SERVERS[1].answers["/api/streams/stats"] = {"active_streams": [{
    "stream_id": "b1", "stream_name": "one", "interface": "ens1f0np0",
    "status": "Running", "tx_count": 700, "rx_count": 0}]}
S, tick = w.statistics_table, lambda n, on: w.server_tree.itemWidget(
    w.server_tree.topLevelItem(n), 2).setChecked(on)
def sent(server):
    return [S.item(1, c).text() for c in range(S.columnCount())
            if S.horizontalHeaderItem(c).text() == f"TG {server} - ens1f0np0"
            and S.item(1, c)]
tick(1, True); say(first=wait(lambda: sent(1) == ["700"]))
tick(1, False); tick(0, True); say(other=wait(lambda: sent(0) and not sent(1)))
w.clear_cached_statistics(); tick(1, True)
wait(lambda: sent(1)); pump(2.3); say(after=sent(1))
""")
    assert out["first"] and out["other"] and out["after"] == ["0"]


LATENCY = """
S = w.stream_statistics_table
def stream(sid, port, status="Running", **more):
    return dict(stream_id=sid, stream_name=sid, interface=port, status=status,
                tx_count=9, rx_count=9, tx_rate=1.0, rx_rate=1.0,
                enable_timestamps=True, **more)
def streams(*those): SERVERS[1].answers["/api/streams/stats"] = {"active_streams": list(those)}
VALUES = {key: 12.3 for key in ("min_us", "avg_us", "p50_us", "p95_us", "p99_us", "max_us")}
SERVERS[1].answers["/api/latency/stats"] = lambda r: dict(VALUES, ok=True)
SERVERS[1].answers["/api/latency/stop"] = {"ok": True}
def paths(since=0): return [one[1].rsplit("/", 1)[1] for one in SERVERS[1].asked[since:]
                            if "/api/latency" in one[1]]
def rounds(n):
    since = len(SERVERS[1].asked)
    wait(lambda: sum(one[1] == "/api/streams/stats" for one in SERVERS[1].asked[since:]) >= n)
    pump(.3); return paths(since)
def cells(): return {S.item(r, 0).text(): [S.item(r, 9).text(), S.item(r, 9).toolTip().split(" ")[0]]
                     for r in range(S.rowCount())}
"""


def test_latency_is_measured_only_for_streams_that_dpdk_sends():
    """The server reads every packet of the port for it. A Scapy stream lost
    most of its rate to that, and has no timestamps to measure."""
    out = run(LATENCY + """
streams(stream("scapy", "ens1f0np0", dpdk_enable=False),
        stream("fell back", "ens2f0np0", dpdk_enable=True, runtime_engine="scapy"),
        stream("rdma", "ens2f0np0", engine="rdma", runtime_engine="rdma"),
        stream("dpdk", "ens3f0", dpdk_enable=True), stream("beside it", "ens3f0"))
w.server_tree.itemWidget(w.server_tree.topLevelItem(1), 2).setChecked(True)
wait(lambda: S.rowCount() == 5 and paths()); asked = rounds(3)
say(cells=cells(), asked=asked)
""")
    assert out["cells"] == {"scapy": ["off", "Scapy"], "fell back": ["off", "Scapy"],
                            "rdma": ["off", "RDMA"], "dpdk": ["12.3", "Latency"],
                            "beside it": ["off", "Scapy"]}
    assert 2 <= len(out["asked"]) <= 4, "one port, not three"


def test_the_measurement_ends_with_the_dpdk_stream():
    """The server lists an ended stream for minutes, and went on measuring for
    it while a Scapy stream sent on the same port."""
    out = run(LATENCY + """
streams(stream("dpdk", "ens1f0np0", dpdk_enable=True))
w.server_tree.itemWidget(w.server_tree.topLevelItem(1), 2).setChecked(True)
wait(lambda: S.rowCount() == 1 and cells()["dpdk"][0] == "12.3"); say(first=paths()[0])
streams(stream("dpdk", "ens1f0np0", "Stopped", dpdk_enable=True), stream("scapy", "ens1f0np0"))
wait(lambda: "stop" in paths()); end = rounds(3)
say(cells=cells(), stops=paths().count("stop"), after=end, last=paths()[-1])
streams(stream("dpdk", "ens1f0np0", dpdk_enable=True)); say(again=rounds(2))
""")
    assert out["first"] == "stats" and out["stops"] == 1 and out["last"] == "stop"
    assert out["after"] == [] and "stats" in out["again"]
    assert out["cells"] == {"dpdk": ["12.3", "Latency"], "scapy": ["off", "Scapy"]}


def test_a_stream_that_stays_below_its_rate_is_marked():
    """A Scapy stream of 100,000 packets/s that reached 12,000 looked healthy."""
    out = run("""
type(w).SLOW_AFTER_S = 3
S = w.stream_statistics_table
now = dict(tx_rate=12000.0, rate_wanted=100000.0)
def stats(request):
    return {"active_streams": [{
        "stream_id": "b1", "stream_name": "one", "interface": "ens1f0np0",
        "status": "running", "tx_count": 5, "rx_count": 0, "rx_rate": 0.0, **now}]}
SERVERS[1].answers["/api/streams/stats"] = stats
cell = lambda: (S.item(0, 5).text(), S.item(0, 5).toolTip()) if S.rowCount() else ("", "")
marked = lambda: "⚠" in cell()[0]
w.server_tree.itemWidget(w.server_tree.topLevelItem(1), 2).setChecked(True)
wait(lambda: cell()[0]); say(first=cell())
wait(marked, 9); say(then=cell())
now["held_back"] = True; wait(lambda: "waits" in cell()[1], 6); say(held=cell()[1])
now["tx_rate"] = 95000.0; wait(lambda: not marked(), 6); say(fast=cell())
now.update(tx_rate=1.0, rate_wanted=3.0); pump(6); say(few=cell())      # 1 or 3 in a second
now.update(tx_rate=0.0, rate_wanted=1000.0, last_error="The port is down"); pump(5); say(down=cell())
now.pop("rate_wanted"); now.pop("last_error"); pump(5); say(older=cell())
""")
    assert out["first"] == ["12.00 Kpps", ""], out["first"]
    assert out["then"][0] == "12.00 Kpps ⚠"
    assert "should send 100,000 packets/s" in out["then"][1] and "DPDK can" in out["then"][1]
    assert "Measure loss" in out["held"]
    assert [out[k][1] for k in ("fast", "few", "down", "older")] == [""] * 4
