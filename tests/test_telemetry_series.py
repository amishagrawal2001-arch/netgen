"""The values of a switch over time: the charts, the tables and the files."""
import csv
import io
import os
import re
import sys
import time
from html.parser import HTMLParser

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from utils import telemetry_client as tc  # noqa: E402
from utils import telemetry_series as ts  # noqa: E402

T0 = 1_800_000_000.0


def series(name, values, step=10, start=T0, **labels):
    return {"name": name, "labels": labels,
            "points": [[start + n * step, v] for n, v in enumerate(values) if v is not None]}


def history(*some, step=10, count=10, now=T0 + 100, **more):
    return ts.read({"start": T0, "end": T0 + count * step, "step": step, "now": now, "mean": 30,
                    "series": list(some), **more}, T0 + 100)


def test_all_times_are_on_the_clock_of_this_computer():
    """That of the server is 60 seconds behind."""
    made = history(series("switch_port_up", [1], port="e1"), now=T0 + 40)
    assert (made.start, made.end) == (T0 + 60, T0 + 160) and made.mean == 30
    assert made.series[0]["points"] == [(T0 + 60, 1.0)]


def test_what_is_asked_for():
    path = ts.path("s1/x", 60, ["switch_port_up"], {"port": "et-0/0/1"}, 30)
    assert path == ("/api/telemetry/switches/s1%2Fx/history?minutes=60&names=switch_port_up"
                    "&where=%7B%22port%22%3A+%22et-0%2F0%2F1%22%7D&points=30")
    assert "switch_port_in_bytes_total" in ts.names_for("ports")
    assert "switch_queue_dropped_packets_total" in ts.names_for("queues")
    assert max(len(ts.names_for(k)) for k in ("ports", "queues", "neighbors")) <= 16


def test_the_charts_of_a_port():
    made = history(series("switch_port_in_bytes_total", [100, 200], port="e1"),
                   series("switch_port_out_bytes_total", [5], port="e1"),
                   series("switch_port_out_discards_total", [0, 3], port="e1"),
                   series("switch_port_in_bytes_total", [9], port="e2"))
    load, drops = ts.port_charts(made, "e1")
    assert (load.title, load.unit) == ("Load", "bit/s")
    assert load.lines == [ts.Line("In", [(T0, 800.0), (T0 + 10, 1600.0)], 0),
                          ts.Line("Out", [(T0, 40.0)], 1)]
    assert (drops.title, drops.lines[0].colour) == ("Drops out", 1), "one line: its title names it"


def test_no_more_lines_than_can_be_told_apart():
    made = history(*(series("switch_port_in_bytes_total", [n], port=f"e{n}") for n in range(1, 13)),
                   series("switch_port_in_errors_total", [1, 2], port="e9"),
                   series("switch_port_out_errors_total", [5, 5], port="e9"))
    load, errors = ts.all_charts(made, "ports")
    assert [line.name for line in load.lines] == [f"e{n}" for n in range(5, 13)]
    assert load.note == "The 8 busiest of 12"
    assert errors.lines == [ts.Line("e9", [(T0, 6.0), (T0 + 10, 7.0)], 4)], "of the same colour"
    assert load.lines[4].name == "e9"
    assert [line.name for line in ts.all_charts(made, "ports", ["e1", "e9"])[0].lines] == ["e1", "e9"]


def test_a_neighbour_that_goes_down_and_is_not_heard():
    made = history(series("switch_session_up", [1, 1, 0, 0, 1, None, None, None, 1, 1, 1],
                          protocol="BGP", neighbor="10.0.0.2"))
    [strip] = ts.strips(made)
    assert strip.name == "BGP 10.0.0.2"
    assert strip.parts == [(T0, T0 + 20, True), (T0 + 20, T0 + 40, False), (T0 + 40, T0 + 50, True),
                           (T0 + 80, T0 + 100, True)]
    assert ts.changes([strip])[-1] == (T0, "BGP 10.0.0.2", True, 20.0)
    assert [c[2] for c in ts.changes([strip])] == [True, None, True, False, True]
    assert ts.changes([strip])[1][3] == 30, "it says for how long nothing was received"


def test_one_value_at_all_of_its_places_or_at_one():
    made = history(*(series("switch_cpu_percent", [n, n + 2], cpu=str(n)) for n in range(10)),
                   series("switch_memory_used_bytes", [5], component="RE0"),
                   series("switch_memory_used_bytes", [7]),
                   series("switch_port_up", [1, 1], port="e10"), series("switch_port_up", [0], port="e9"))
    [chart] = ts.value_chart(made, "switch_cpu_percent")
    assert (chart.title, chart.unit, chart.note) == ("CPU", "%", "The 8 highest of 10")
    assert [line.name for line in chart.lines] == [f"cpu {n}" for n in range(2, 10)]
    [chart] = ts.value_chart(made, "switch_memory_used_bytes")
    assert [line.name for line in chart.lines] == ["The switch", "RE0"]
    [chart] = ts.value_chart(made, "switch_memory_used_bytes", {})
    assert chart.lines == [ts.Line("Value", [(T0, 7.0)])], "that of the switch, not of a part"
    assert ts.value_chart(made, "switch_memory_used_bytes", {"component": "RE1"}) == []
    assert [s.name for s in ts.strips(made, "switch_port_up")] == ["e9", "e10"]
    assert [s.name for s in ts.strips(made, "switch_port_up", {"port": "e10"})] == ["e10"]
    assert ts.value_text(1234567.0, ts.value_unit("switch_memory_used_bytes")) == "1,234,567 bytes"
    assert ts.value_unit("switch_port_in_packets_total") == "packets a second"
    assert not ts.can_be_drawn("switch_neighbor_info") and not ts.can_be_drawn("switch_port_ifindex")


def test_the_table_over_time():
    made = history(series("switch_port_in_bytes_total", [1, 2], port="e10"),
                   series("switch_port_in_bytes_total", [3, 4], port="e9"),
                   series("switch_port_out_discards_total", [None, 0.5], port="e9"))
    heads, units, rows = ts.table(made, "ports")
    assert heads == ["In", "Drops/s out"] and units == ["bit/s", "a second"]
    assert rows == [(T0 + 10, "e9", [32.0, 0.5]), (T0 + 10, "e10", [16.0, None]),
                    (T0, "e9", [24.0, None]), (T0, "e10", [8.0, None])]
    assert len(ts.table(made, "ports", ["e9"])[2]) == 2
    queue = history(series("switch_queue_used_bytes", [7], port="e1", queue="3"))
    assert ts.table(queue, "queues")[2] == [(T0, "e1 queue 3", [7.0])]


@pytest.mark.parametrize("value, unit, text", [
    (None, "bit/s", "—"), (0, "a second", "0"), (0.5, "a second", "0.5"), (0.001, "a second", "under 0.01"),
    (12.34, "packets/s", "12.3"), (5.04e6, "packets/s", "5.04 M"), (3.98e11, "bit/s", "398 Gbit/s"),
    (1.2e6, "B", "1.2 MB")])
def test_a_value_as_text(value, unit, text):
    assert ts.rate_text(value, unit) == text


@pytest.mark.parametrize("low, high, wanted", [
    (0, 398e9, [0, 100e9, 200e9, 300e9, 400e9]), (0, 1, [0, 0.25, 0.5, 0.75, 1]),
    (-1.69, -1.6, [-1.7, -1.675, -1.65, -1.625, -1.6]), (0, 0, [0, 0.25, 0.5, 0.75, 1]),
    (45, 45, None), (0, 7e-9, None), (1e18, 1.0001e18, None)])
def test_round_numbers_beside_a_chart(low, high, wanted):
    found = ts.ticks(low, high)
    assert found[0] <= low and found[-1] >= high and 2 <= len(found) <= 7
    assert wanted is None or found == pytest.approx(wanted)
    texts = [ts.tick_text(v, found[1] - found[0], "dBm") for v in found]
    assert abs(high) >= 1000 or len(set(texts)) == len(texts)


@pytest.mark.parametrize("minutes", [5, 15, 60, 360, 1440, 10080])
def test_the_times_below_a_chart(minutes):
    found = ts.time_ticks(T0 - minutes * 60, T0, 12)
    assert 2 <= len(found) <= 13
    assert all(T0 - minutes * 60 <= at <= T0 and text for at, text in found)
    if minutes <= 1440:
        assert all(re.fullmatch(r"\d\d:\d\d", text) for _at, text in found)
    else:
        assert found[0][1][:1].isdigit() and len({text for _at, text in found}) == len(found)


def test_a_line_is_broken_where_nothing_was_received():
    chart = ts.Chart("Load", "bit/s", [ts.Line("In", [(T0, 1), (T0 + 10, 2), (T0 + 60, 3), (T0 + 90, 4),
                                                      (T0 + 100, 5)])])
    drawing = ts.draw(chart, T0, T0 + 100, 10, 600)
    assert [(m.kind, len(m.at)) for m in drawing.marks if m.kind in ("line", "dot")] == [
        ("line", 2), ("dot", 1), ("line", 2)]
    left, top, right, bottom = drawing.plot
    assert all(left <= x <= right and top <= y <= bottom for m in drawing.marks
               if m.kind in ("line", "dot") for x, y in m.at)
    assert not [m for m in drawing.marks if m.kind == "key"], "one line needs no legend"


def test_what_the_pointer_finds():
    chart = ts.Chart("Load", "bit/s", [ts.Line("In", [(T0, 1), (T0 + 10, 2)]),
                                       ts.Line("Out", [(T0 + 10, 3)])])
    assert ts.near(chart, T0 + 7, 10) == (T0 + 10, [2, 3])
    assert ts.near(chart, T0 + 2, 10) == (T0, [1, None])
    assert ts.near(chart, T0 + 90, 10) == (None, [])
    assert ts.near(ts.Chart("", "", []), T0, 10) == (None, [])


def test_no_drops_need_no_empty_chart():
    drawing = ts.draw(ts.Chart("Errors", "a second", [ts.Line("e1", [(T0, 0.0)])]), T0, T0 + 1, 1, 600)
    assert drawing.height < 30 and drawing.marks[-1].text == "none in this time"


class Page(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.open, self.tags, self.said = [], [], []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        if tag not in ("meta", "line", "polyline", "rect", "circle", "br"):
            self.open.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.tags.append(tag)

    def handle_endtag(self, tag):
        assert self.open.pop() == tag

    def handle_data(self, data):
        self.said.append(data)


def test_the_report_is_a_whole_page_without_code_from_a_device():
    bad = "<script>alert(1)</script>"
    latest = {"now": T0 + 40, "values": [
        {"name": "switch_port_up", "labels": {"port": "e1"}, "value": 1, "time": T0 + 38},
        {"name": "switch_port_in_bytes_total", "labels": {"port": "e1"}, "value": 9, "rate": 100,
         "time": T0 + 38},
        {"name": "switch_neighbor_info", "value": 1, "labels": {"port": "e1", "neighbor": bad}},
        {"name": "switch_session_up", "value": 0, "labels": {"protocol": "BGP", "neighbor": bad}}]}
    made = history(series("switch_port_in_bytes_total", [100, 200, 300], port="e1"),
                   series("switch_port_out_bytes_total", [1, 2, 3], port="e1"),
                   series("switch_session_up", [1, 0], protocol="BGP", neighbor=bad),
                   series("switch_queue_out_bytes_total", [5, 6], port="e1", queue="3"))
    text = ts.report_html(bad, "tgen-a", latest, made, "The switch doesn't have: PFC.", "by netgen", 60)
    page = Page(text)
    assert page.open == [] and page.tags.count("script") == 1 and bad not in text
    said = " ".join(page.said)
    assert "BGP is down" in said and "doesn't have: PFC" in said and "These values as a table" in said
    assert tc.clock(T0 + 98) in said, "on the clock of this computer"
    assert page.tags.count("svg") == 5      # all ports in and out, neighbours, e1, queues
    assert "http" not in text.replace("http://www.w3.org", ""), "it needs nothing from elsewhere"


def test_the_table_for_a_spreadsheet():
    text = ts.csv_file(history(
        series("switch_port_in_bytes_total", [100], port="e10"),
        series("switch_port_in_bytes_total", [1], port="=cmd()"),
        series("switch_optic_in_power_dbm", [-1.5], component="x1", channel="0"),
        series("switch_session_up", [0], protocol="BGP", neighbor="-x")))
    rows = list(csv.DictReader(io.StringIO(text)))
    assert rows[0] == {"Time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(T0)), "Port": "",
                       "Queue": "", "Neighbour": "", "Part": "x1, channel 0",
                       "What": "Optic in power", "Value": "-1.5", "Unit": "dBm",
                       "Name in the database": "switch_optic_in_power_dbm"}
    assert [r["Port"] for r in rows] == ["", "", "'=cmd()", "e10"], "no formulas"
    load = rows[-1]
    assert (load["What"], load["Value"], load["Unit"]) == ("Port in, load", "800", "bit/s")
    assert rows[1]["Unit"] == "1 is up, 0 is down" and rows[1]["Neighbour"] == "BGP -x"


def test_the_name_of_the_file():
    assert re.fullmatch(r"netgen-telemetry-a-b-\d{8}-\d{4}\.csv", ts.file_name("../a/b", "csv"))
