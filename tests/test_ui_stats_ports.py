"""Interface Statistics: what the ports sent, received and lost."""
import pytest

pytest.importorskip("PyQt5")
from tests.ui_streams import UNTICKED, run  # noqa: E402

SERVER = """
A, B, C = PORTS
# What the server says: its streams, and the counters since it booted.
rows, boot = {}, {name: [5000, 7000] for name in PORTS}
def stream_is(sid, status, tx, rx=None, run=1, to=B, **more):
    rows[sid] = dict({"stream_id": sid, "stream_name": sid, "interface": A,
        "rx_interface": to, "status": status, "tx_count": tx,
        "rx_count": tx if rx is None else rx, "tx_rate": 0.0, "rx_rate": 0.0,
        "frame_size": 100, "flow_tracking_enabled": True,
        "started_at": f"2026-01-01T00:00:{run:02}" if run else None}, **more)
def ports_are(**counts):
    '''a=sent, b=received, c=received: that many more.'''
    for name, count in counts.items():
        boot[dict(a=A, b=B, c=C)[name]][name != "a"] += count
def serve(server, rows, boot):
    server.answers["/api/streams/stats"] = lambda _r: {
        "active_streams": json.loads(json.dumps(list(rows.values())))}
    server.answers["/api/interfaces"] = lambda _r: [
        port(name, tx=tx, rx=rx) for name, (tx, rx) in boot.items()]
serve(SERVERS[1], rows, boot)
"""
LOOK = """
for t in (w.timer, w.stream_stats_timer): t.stop()
S, looks, finish = w.statistics_table, [], w._on_stats_fetch_finished
def finished():
    finish(); looks.append(1)
w._on_stats_fetch_finished = finished
def look():
    '''One poll. Sent of port A, Received of port B, Packets Lost of all.'''
    wait(lambda: not (w._stats_worker and w._stats_worker.isRunning())); pump(.1)
    seen = len(looks); w.fetch_and_update_statistics()
    wait(lambda: len(looks) > seen)
    return shown()
def cell(row, name, tg=1):
    for c in range(S.columnCount()):
        if S.horizontalHeaderItem(c).text() == f"TG {tg} - {name}" and S.item(row, c):
            return S.item(row, c).text()
def shown(tg=1):
    return [cell(1, A, tg), cell(2, B, tg)] + [cell(10, p, tg) for p in PORTS]
def tip(name, tg=1):
    return next(S.item(10, c).toolTip() for c in range(S.columnCount())
                if S.horizontalHeaderItem(c).text() == f"TG {tg} - {name}")
def tick(server, on=True):
    w.server_tree.itemWidget(w.server_tree.topLevelItem(server), 2).setChecked(on)
tick(1); pump(.3)
"""
DASH = "—"


def client(code, before=""):
    return run(LOOK + code, UNTICKED + SERVER + before)


def test_a_run_between_two_looks_counts():
    """A stream of 1 second had ended when the client looked."""
    out = client("""
say(first=look())
stream_is("b1", "Stopped", 1000, 900, run=5); ports_are(a=1000, b=900)
say(short=look(), stays=look())
stream_is("b1", "Stopped", 500, run=7); ports_are(a=500, b=500); say(next=look())
# It ended before this client looked, but an older server lists it only now.
stream_is("before", "Stopped", 300, run=1); say(late=look())
""", """
stream_is("old", "Stopped", 900, run=3)
""")
    assert out["first"] == ["0", "0"] + [DASH] * 3
    assert out["short"] == out["stays"] == ["1,000", "900", "100", "100", DASH]
    assert out["next"][:2] == out["late"][:2] == ["1,500", "1,400"]


def test_another_session_has_its_own_counts():
    out = client("""
T2 = w.stream_statistics_table
stream_is("b1", "Running", 6000, 5000); look()
stream_is("b1", "Running", 7000, 5100); ports_are(a=1000, b=100); before = look()
w.clear_cached_statistics()
stream_is("b1", "Running", 9000, 7100); ports_are(a=2000, b=2000); look()
former = next(s for s in w.server_interfaces if s["address"] == SERVERS[1].url)
w._open_session_file(OTHER); opened = [shown(), T2.rowCount()]
# Answers of the other server that come only now.
late = json.loads(json.dumps([rows["b1"]]))
w._on_poll_stream_stats_fetched(former, late); w._on_poll_finished()
opened += [shown(), T2.rowCount()]; w._pending_stats_data = {}
w._on_interfaces_fetched(former, {"interfaces": [port(p, tx=9999, rx=9999) for p in PORTS]})
w._on_stream_stats_fetched(former, late); finish()
opened += [shown(), T2.rowCount()]; lost = []
for sent in (0, 100, 200):          # on the other server, with the same names
    if sent: rows2["b1"].update(tx_count=sent, rx_count=sent, seq_expected=sent,
                                seq_missing=0)
    boot2[A][0], boot2[B][1] = 40 + sent, 50 + sent
    look(); lost.append(shown())
say(before=before, opened=opened, lost=lost,
    stream=[w.stream_statistics_table.item(0, c).text() for c in (3, 4, 10)])
# The same server again: nothing is lost.
w._open_session_file(OTHER); say(again=[shown(), look()])
""", """
SERVERS.append(Server())
stream_is("b1", "Running", 0, tx_rate=100.0); rows2 = {"b1": rows.pop("b1")}
boot2 = {name: [40, 50] for name in PORTS}; serve(SERVERS[2], rows2, boot2)
OTHER = TMP + "/other.json"
json.dump({"servers": [{"tg_id": 1, "address": SERVERS[2].url, "online": True,
                        "interfaces": [port(p) for p in PORTS]}],
           "selected_servers": [SERVERS[2].url],
           "streams": {"TG 1 - Port: ens1f0np0": [stream("b1", "one")]},
           "devices": {}}, open(OTHER, "w"))
""")
    assert out["before"][:4] == ["7,000", "5,100", "900", "900"]
    assert out["opened"] == [[None] * 5, 0] * 3, "of the other server"
    assert [r[:2] for r in out["lost"]] == [["0", "0"], ["100", "100"], ["200", "200"]]
    assert [r[2] for r in out["lost"]] == [DASH, "0", "0"], "invented loss"
    assert out["stream"] == ["200", "200", "0.00%"]
    assert out["again"] == [out["lost"][-1]] * 2


def test_clear_stats_with_an_older_server():
    """It does not list an ended stream while another one runs."""
    out = client("""
look()
stream_is("b1", "Running", 10000, run=2); stream_is("b2", "Running", 50, run=2); look()
gone = rows.pop("b1"); stream_is("b2", "Running", 60, run=2); say(kept=look()[:2])
w.clear_cached_statistics(); say(cleared=look()[:2])
rows.update(b1=dict(gone, status="Stopped", tx_count=18000, rx_count=18000))
rows["b2"]["status"] = "Stopped"; say(tail=look()[:2])
# Without Clear Stats it is counted, and so is all of the next run.
stream_is("b1", "Running", 500, run=9); stream_is("b2", "Running", 60, run=2); look()
rows.pop("b1"); look(); stream_is("b1", "Running", 25000, run=11); say(next=look()[:2])
# The same with a server that does not say when a run started.
stream_is("b3", "Running", 700, run=0); look()
rows.pop("b3"); look(); stream_is("b3", "Running", 900, run=0); say(no_time=look()[:2])
""")
    assert out["kept"] == ["10,060"] * 2
    assert out["cleared"] == out["tail"] == ["0", "0"], "from before the click"
    assert out["next"] == ["25,500"] * 2
    assert out["no_time"] == ["27,100"] * 2


def test_clear_stats_while_no_server_is_shown():
    out = client("""
stream_is("b1", "Running", 700); say(first=look()[:2])
tick(1, False); w.server_tree.clearSelection(); pump(.3)
stream_is("b1", "Running", 5000); look(); w.clear_cached_statistics()
tick(1); pump(.3); say(after=look()[:2])
stream_is("b1", "Running", 5100); say(more=look()[:2])
""")
    assert out["first"] == ["700"] * 2
    assert out["after"] == ["0"] * 2 and out["more"] == ["100"] * 2


def test_apply_on_an_ended_stream_does_not_count_it_again():
    """The server says that it runs, with the counts and the start of the run
    that has ended."""
    out = client("""
look()
stream_is("b1", "Running", 5000, run=2); look()
stream_is("b1", "Stopped", 5001, run=2); say(ended=look()[:2])
stream_is("b1", "Running", 5001, run=2); say(applied=look()[:2])
stream_is("b1", "Running", 100, run=2); say(counts=look()[:2])
""")
    assert out["ended"] == out["applied"] == ["5,001"] * 2
    assert out["counts"] == ["5,101"] * 2


def test_packets_lost_of_a_port_that_sends_to_two():
    out = client("""
look()
stream_is("b1", "Running", 1, run=2); stream_is("b2", "Running", 1, run=2, to=C)
ports_are(a=25000, b=5000, c=20000); say(both=look())
rows["b1"]["status"] = "Stopped"; ports_are(a=4000, c=4000); say(one=look())
# One answer about the ports fails, the one about the streams does not.
ports = SERVERS[1].answers.pop("/api/interfaces"); say(failed=look())
SERVERS[1].answers["/api/interfaces"] = ports; w._stats_server_backoff.clear()
for server in w.server_interfaces: server["online"] = True
ports_are(a=4000, c=4000); say(after=[look(), look()])
ports_are(a=1000, c=900); say(lost=look())
stream_is("b1", "Running", 1, run=8); ports_are(a=3000, b=1900, c=1000); say(again=look())
for sid in rows: rows[sid]["status"] = "Stopped"
look(); say(ended=look())
# Only A to B now: nothing is known about C any more.
stream_is("b1", "Running", 1, run=20); ports_are(a=1000, b=995); say(new=look())
""")
    assert out["both"][2:] == out["one"][2:] == ["0"] * 3
    assert [r[2:] for r in [out["failed"]] + out["after"]] == [["0"] * 3] * 3
    assert out["lost"][2:] == ["100"] * 3
    assert out["again"][2:] == out["ended"][2:] == ["200"] * 3
    assert out["new"][2:] == ["5", "5", DASH]


def test_packets_lost_says_when_it_can_not_know():
    out = client("""
look()
stream_is("b1", "Running", 1, run=2); ports_are(a=1000, b=1000); say(one=look())
stream_is("b2", "Running", 1, run=4, to=C); ports_are(a=2000, b=1000, c=1000)
say(two=look(), why=tip(A)); w.clear_cached_statistics()
ports_are(a=2000, b=1000, c=990); say(cleared=look(), quiet=tip(A))
w.removed_interfaces.add(f"TG 1 - {C}"); say(hidden=look(), why_hidden=tip(A))
""", """
boot[C] = [0, 0]    # so there was no count of it before its stream
""")
    assert out["one"][2:] == ["0", "0", DASH]
    assert out["two"][2:] == [DASH] * 3 and "Clear Stats" in out["why"]
    assert out["cleared"][2:] == ["10"] * 3 and not out["quiet"]
    assert out["hidden"][2:] == [DASH, DASH, None] and "hidden" in out["why_hidden"]


def test_packets_lost_while_rdma_sends_too():
    """Its peer is an address: what the port sent was compared with the
    answers that it received itself, "93.44%" lost for a test without loss."""
    out = client("""
look()
stream_is("b1", "Running", 0, to=A, engine="rdma", run=2); ports_are(a=50000); boot[A][1] += 3000; say(rdma=look(), why=tip(A))
stream_is("b2", "Running", 1, run=3); ports_are(a=1000, b=1000); say(both=look())
for sid in rows: rows[sid]["status"] = "Stopped"
look(); say(ended=look())
stream_is("b2", "Running", 1, run=9); ports_are(a=1000, b=995); say(new=look())
""")
    assert out["rdma"][2:] == [DASH] * 3 and "RDMA" in out["why"]
    assert out["both"][2:] == out["ended"][2:] == [DASH] * 3
    assert out["new"][2:] == ["5", "5", DASH]


def test_clear_stats_and_then_a_second_stream_on_the_first_server():
    """All its counts are from one look, also when another server is open."""
    out = client("""
rows0, boot0 = {}, {name: [5000, 7000] for name in PORTS}
serve(SERVERS[0], rows0, boot0); tick(0); pump(.3)
def sent_to(port, count):
    boot0[A][0] += count; boot0[port][1] += count
look(); stream_is("b1", "Running", 1, run=2); rows0["a1"] = rows["b1"]
sent_to(B, 1000); look(); say(one=shown(0)); w.clear_cached_statistics()
stream_is("b2", "Running", 1, run=4, to=C); rows0["a2"] = rows["b2"]
sent_to(B, 1000); sent_to(C, 1000); look(); say(two=shown(0), why=tip(A, 0))
""")
    assert out["one"][2:] == ["0", "0", DASH]
    assert out["two"][2:] == ["0"] * 3 and not out["why"]


def test_another_session_without_that_server():
    out = client("""
T2 = w.stream_statistics_table
def heads():
    return [S.horizontalHeaderItem(c).text() for c in range(S.columnCount())]
stream_is("b1", "Running", 7000); look(); before = [heads(), T2.rowCount()]
w._open_session_file(OTHER); opened = [heads(), T2.rowCount()]
look(); say(before=before, opened=opened, polled=[heads(), T2.rowCount()])
# The same server comes back: its counts begin again.
w._open_session_file(TMP + "/session.json"); tick(1); pump(.3); say(back=look()[:2])
""", """
OTHER = TMP + "/other.json"
json.dump({"servers": [{"tg_id": 0, "address": SERVERS[0].url, "online": True,
                        "interfaces": [port(p) for p in PORTS]}],
           "streams": {}, "devices": {}}, open(OTHER, "w"))
""")
    assert out["before"] == [[f"TG 1 - ens{n}f0np0" for n in (1, 2, 3)], 1]
    assert out["opened"] == out["polled"] == [[], 0], "its ports stay in the table"
    assert out["back"] == ["7,000"] * 2


def test_a_stream_that_had_ended_is_not_shown_running():
    """The toggle sent a stop for it instead of a start."""
    out = client("""
seen = []
for n in range(3):
    stream_is("b2", "Running", 100 + n, run=2); look(); seen.append([dot("b1"), dot("b2")])
# An older server lists it only when the other one has ended.
stream_is("b3", "Stopped", 800, run=1); look(); say(seen=seen, late=dot("b3"))
""", """
stream_is("b2", "Running", 100, run=2); stream_is("b1", "Stopped", 700, run=1)
STREAMS["TG 1 - Port: ens1f0np0"][0]["status"] = "running"      # when it was saved
write_session()
""")
    assert out["seen"] == [["Stopped", "Running"]] * 3 and out["late"] == "Stopped"


def test_a_port_of_another_server_is_up_to_date():
    """It was one look behind: its server's answer is handled first. And a card
    that does not count what it sends left Packets Lost empty without a word."""
    out = client("""
tick(0); pump(.3)
def far():
    look(); return [cell(1, A), cell(2, B, 0), cell(10, A), cell(10, B, 0)]
far()
stream_is("s1", "Running", 1000, 900, run=5, to=f"{B} on TG 0"); far_boot[B][1] += 900
say(mute=far(), why=tip(A))
stream_is("s1", "Running", 2000, 1900, run=5, to=f"{B} on TG 0"); ports_are(a=2000); far_boot[B][1] += 1000
say(both=far(), clear=tip(A))
slow.append(True); say(slow=far(), why_slow=[tip(A), tip(B, 0)])
""", """
far_boot = {name: [5000, 7000] for name in PORTS}
serve(SERVERS[0], {}, far_boot)
slow = []           # this card's counters are seconds old
SERVERS[1].answers["/api/interfaces"] = lambda _r: [dict(
    port(name, tx=tx, rx=rx), counters_refresh_seconds=5 if slow and name == A else 0) for name, (tx, rx) in boot.items()]
STREAMS["TG 1 - Port: " + A][0].update(stream_id="s1", rx_port=f"TG 0 - {B}")
write_session()
""")
    assert out["mute"] == ["1,000", "900", DASH, DASH]
    assert out["why"] == "Not known: the card that sends does not count its packets."
    assert out["both"] == ["2,000", "1,900", "100", "100"] and out["clear"] == ""
    assert out["slow"] == ["2,000", "1,900", DASH, DASH]
    assert all("refreshes its counters only every few seconds" in why for why in out["why_slow"])


def test_the_filter_puts_two_ports_side_by_side():
    out = client("""
tick(0); look()
def ports(): return [S.horizontalHeaderItem(c).text() for c in range(S.columnCount()) if not S.isColumnHidden(c)]
say(all=len(ports())); F = w.port_filter_edit
F.setText("ENS2"); say(two=ports()); look(); say(stays=ports())
import csv, io
def exported():
    out = io.StringIO(); w._dump_table_to_csv(csv.writer(out), "Interface Statistics", S)
    return [len(row) for row in list(csv.reader(io.StringIO(out.getvalue())))[1:]]
say(csv=exported()); F.setText("tg 1 - ens1"); say(one=ports()); F.setText("none"); say(none=ports()); F.clear(); say(again=len(ports()))
""")
    assert out["all"] == out["again"] == 6
    assert out["two"] == out["stays"] == ["TG 0 - ens2f0np0", "TG 1 - ens2f0np0"]
    assert set(out["csv"]) == {3} and out["one"] == ["TG 1 - ens1f0np0"] and out["none"] == []
