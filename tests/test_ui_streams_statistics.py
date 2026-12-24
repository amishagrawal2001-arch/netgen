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
