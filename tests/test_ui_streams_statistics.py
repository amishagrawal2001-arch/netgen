"""Clear Stats and Export CSV of the statistics tables."""
import pytest

pytest.importorskip("PyQt5")
from tests.ui_streams import LIVE, run  # noqa: E402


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
