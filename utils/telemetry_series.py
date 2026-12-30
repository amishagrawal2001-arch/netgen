"""The values of a switch over time: what to ask the server for, and the tables,
the charts and the files that are made of the answer. A chart is a list of
marks, so that the window and the report draw the same one."""
from __future__ import annotations

import csv
import html
import io
import json
import math
import re
import time
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple
from urllib.parse import quote, urlencode

from utils import telemetry_client as tc

RANGES = ((5, "5 minutes"), (15, "15 minutes"), (60, "1 hour"), (360, "6 hours"),
          (1440, "24 hours"), (10080, "7 days"))
MOST_LINES = 8          # more can't be told apart by their colour
MOST_PORTS = 40         # with charts of their own in a report

Point = Tuple[float, float]


class Line(NamedTuple):
    name: str
    points: List[Point]         # (when, on the clock of this computer; value)
    colour: int = -1            # which one of LIGHT and DARK, -1: by its place in the chart


class Chart(NamedTuple):
    title: str
    unit: str                   # "bit/s", "" for a number
    lines: List[Line]
    note: str = ""


class Strip(NamedTuple):
    """Up and down of a neighbour"""
    name: str
    parts: List[Tuple[float, float, bool]]      # (from, to, up)


class History(NamedTuple):
    start: float
    end: float
    step: float
    series: List[Dict[str, Any]]                # {"name", "labels", "points"}
    mean: float = 0     # what is a second is the mean of so many seconds


# (title, unit, factor, ((name in the legend, end of the name in the database), …))
_PORT = (
    ("Load", "bit/s", 8, (("In", "in_bytes_total"), ("Out", "out_bytes_total"))),
    ("Packets", "packets/s", 1, (("In", "in_packets_total"), ("Out", "out_packets_total"))),
    ("Drops and errors", "a second", 1, (
        ("Drops in", "in_discards_total"), ("Drops out", "out_discards_total"),
        ("Errors in", "in_errors_total"), ("Errors out", "out_errors_total"))))
_QUEUE = (
    ("Load", "bit/s", 8, (("Out", "out_bytes_total"),)),
    ("Packets", "packets/s", 1, (("Out", "out_packets_total"),)),
    ("Drops and ECN", "a second", 1, (("Dropped", "dropped_packets_total"),
                                      ("ECN marked", "ecn_marked_packets_total"))),
    ("Waiting", "B", 1, (("Waiting", "used_bytes"),)))


# ─── to ask for them ─────────────────────────────────────────────────────────

def path(switch_id: str, minutes: int, names: Iterable[str], where: Dict[str, str],
         points: int = 240) -> str:
    return (f"/api/telemetry/switches/{quote(switch_id, safe='')}/history?" + urlencode({
        "minutes": minutes, "names": ",".join(names), "where": json.dumps(where),
        "points": points}))


def names_for(kind: str) -> List[str]:
    """What the charts of "ports", "queues" and "neighbors" are made of"""
    if kind == "neighbors":
        return ["switch_session_up"]
    start, charts = ("switch_queue_", _QUEUE) if kind == "queues" else ("switch_port_", _PORT)
    return [start + end for _title, _unit, _factor, lines in charts for _name, end in lines]


def read(said: Dict[str, Any], now: Optional[float] = None) -> History:
    """`now`: when the answer came. The clock of a server can be wrong; all
    times are shown on that of this computer."""
    ahead = (time.time() if now is None else now) - float(said["now"])
    return History(said["start"] + ahead, said["end"] + ahead, float(said["step"]), [
        {**one, "points": [(at + ahead, float(value)) for at, value in one["points"]]}
        for one in said["series"]], float(said.get("mean") or 0))


# ─── what the charts and the tables show ─────────────────────────────────────

def _times(points: List[Point], factor: float) -> List[Point]:
    return points if factor == 1 else [(at, value * factor) for at, value in points]


def _one(history: History, start: str, charts, where: Dict[str, str]) -> List[Chart]:
    has = {s["name"]: s["points"] for s in history.series
           if all(s["labels"].get(k) == v for k, v in where.items())}
    found = []
    for title, unit, factor, lines in charts:
        some = [Line(name, _times(has[start + end], factor), n)
                for n, (name, end) in enumerate(lines) if has.get(start + end)]
        if len(some) == 1 < len(lines):     # it has no legend, so its title says what it is
            name = some[0].name
            title = name if title.startswith("Drops") else f"{title} {name.lower()}"
        if some:
            found.append(Chart(title, unit, some))
    return found


def port_charts(history: History, port: str) -> List[Chart]:
    return _one(history, "switch_port_", _PORT, {"port": port})


def queue_charts(history: History, port: str, queue: str) -> List[Chart]:
    return _one(history, "switch_queue_", _QUEUE, {"port": port, "queue": queue})


def all_charts(history: History, kind: str, only: Optional[Iterable[str]] = None) -> List[Chart]:
    """All ports, or all queues, in one chart for each thing: the busiest."""
    start = "switch_queue_" if kind == "queues" else "switch_port_"
    only = None if only is None else set(only)
    sums: Dict[str, float] = {}
    by_name: Dict[str, Dict[str, List[Point]]] = {}
    for one in history.series:
        name = line_name(one["labels"])
        if one["points"] and (only is None or name in only):
            by_name.setdefault(one["name"], {})[name] = one["points"]
            if one["name"].endswith("_bytes_total"):
                sums[name] = sums.get(name, 0) + sum(v for _at, v in one["points"])
    everyone = {name for lines in by_name.values() for name in lines}
    busiest = sorted(everyone, key=lambda n: (-sums.get(n, 0), tc.natural(n)))[:MOST_LINES]
    busiest.sort(key=tc.natural)        # so a port keeps its colour while the load changes
    note = f"The {MOST_LINES} busiest of {len(everyone)}" if len(everyone) > MOST_LINES else ""
    both = kind != "queues"
    found = []
    for title, unit, factor, end in (
            ("Load in", "bit/s", 8, "in_bytes_total"), ("Load out", "bit/s", 8, "out_bytes_total"),
            ("Drops", "a second", 1, "discards_total" if both else "dropped_packets_total"),
            ("Errors", "a second", 1, "errors_total")):
        lines = []
        for colour, name in enumerate(busiest):
            if end in ("discards_total", "errors_total"):
                parts = [by_name.get(f"{start}{way}_{end}", {}).get(name) for way in ("in", "out")]
                points = added([p for p in parts if p])
            else:
                points = by_name.get(start + end, {}).get(name)
            if points:
                lines.append(Line(name, _times(points, factor), colour))
        if lines:
            found.append(Chart(title, unit, lines, note))
    return found


def added(parts: List[List[Point]]) -> List[Point]:
    """The sum of several lines"""
    if len(parts) < 2:
        return parts[0] if parts else []
    sums: Dict[float, float] = {}
    for points in parts:
        for at, value in points:
            sums[at] = sums.get(at, 0) + value
    return sorted(sums.items())


def can_be_drawn(name: str) -> bool:
    """Whether a value says something over time: names and numbers of ports don't."""
    return not name.endswith(("_info", "_ifindex"))


def values_of(history: History, name: str, labels: Optional[Dict[str, str]] = None
              ) -> List[Tuple[str, List[Point]]]:
    """[(where, its points)] of one value: everywhere, or where the labels are
    exactly these. The switch's own memory has none, that of a part has one."""
    return sorted(((tc.where_text(name, one["labels"]), one["points"]) for one in history.series
                   if one["name"] == name and one["points"]
                   and (labels is None or one["labels"] == labels)), key=lambda v: tc.natural(v[0]))


def value_unit(name: str) -> str:
    unit = next((u for end, u in tc._UNITS if name.endswith(end)), "")
    if name.endswith("_total"):
        return f"{unit or 'more'} a second"
    return {"bytes": "B"}.get(unit, unit)


def value_chart(history: History, name: str, labels: Optional[Dict[str, str]] = None
                ) -> List[Chart]:
    """One value, everywhere or at one place"""
    found = values_of(history, name, labels)
    if not found:
        return []
    highest = sorted(found, key=lambda v: -sum(n for _at, n in v[1]) / len(v[1]))[:MOST_LINES]
    note = f"The {MOST_LINES} highest of {len(found)}" if len(found) > MOST_LINES else ""
    whole = "The switch" if len(found) > 1 else "Per second" if name.endswith("_total") else "Value"
    return [Chart(tc.value_name(name), value_unit(name), [
        Line(where or whole, points)
        for where, points in found if any(points is h[1] for h in highest)], note)]


def strips(history: History, name: str = "switch_session_up",
           labels: Optional[Dict[str, str]] = None) -> List[Strip]:
    """When each neighbour, or what else has such a value, was up"""
    found = []
    for one in history.series:
        if one["name"] != name or not one["points"] or (
                labels is not None and one["labels"] != labels):
            continue
        parts: List[Tuple[float, float, bool]] = []
        for at, value in one["points"]:
            up = bool(value)
            if parts and parts[-1][2] == up and at - parts[-1][1] <= 1.5 * history.step:
                parts[-1] = (parts[-1][0], at + history.step, up)
            else:
                if parts:       # it lasts until the next one, not longer
                    parts[-1] = (parts[-1][0], min(parts[-1][1], at), parts[-1][2])
                parts.append((at, at + history.step, up))
        parts[-1] = (parts[-1][0], min(parts[-1][1], history.end), parts[-1][2])
        found.append(Strip(tc.where_text(name, one["labels"]) or "Value", parts))
    return sorted(found, key=lambda s: tc.natural(s.name))


# ─── as a table ──────────────────────────────────────────────────────────────

def rate_text(value: Optional[float], unit: str) -> str:
    """A value as the charts and the tables show it"""
    if value is None:
        return "—"
    if unit in ("bit/s", "B"):
        return tc.scaled(value, unit)
    if value and abs(value) < 1000:
        digits = 0 if abs(value) >= 100 else 1 if abs(value) >= 10 else 2
        text = f"{value:,.{digits}f}"
        text = text.rstrip("0").rstrip(".") if digits else text
        return text if text not in ("0", "-0") else "under 0.01"
    return tc.scaled(value, "") if value else "0"


def value_text(value: float, unit: str) -> str:
    """One value of All Values, as exact as in its table"""
    if unit == "bit/s":
        return tc.scaled(value, unit)
    return " ".join(filter(None, (tc.number_text(value), {"B": "bytes"}.get(unit, unit))))


def table(history: History, kind: str, only: Optional[Iterable[str]] = None
          ) -> Tuple[List[str], List[str], List[Tuple[float, str, List[Optional[float]]]]]:
    """Ports or queues over time: (the columns, their units, [(when, port or
    "port queue 3", values)]), the newest first."""
    start, charts = ("switch_queue_", _QUEUE) if kind == "queues" else ("switch_port_", _PORT)
    columns = [(HEADS[end], unit, factor, start + end)
               for _title, unit, factor, lines in charts for _name, end in lines]
    only, rows, has = None if only is None else set(only), {}, set()
    for one in history.series:
        n = next((n for n, column in enumerate(columns) if column[3] == one["name"]), None)
        name = line_name(one["labels"])
        if n is None or only is not None and name not in only:
            continue
        for at, value in one["points"]:
            rows.setdefault((at, name), [None] * len(columns))[n] = value * columns[n][2]
            has.add(n)
    keep = sorted(has)
    return ([columns[n][0] for n in keep], [columns[n][1] for n in keep],
            [(at, name, [values[n] for n in keep]) for (at, name), values in sorted(
                rows.items(), key=lambda r: (-r[0][0], tc.natural(r[0][1])))])


HEADS = {
    "in_bytes_total": "In", "out_bytes_total": "Out", "in_packets_total": "Packets/s in",
    "out_packets_total": "Packets/s out", "in_discards_total": "Drops/s in",
    "out_discards_total": "Drops/s out", "in_errors_total": "Errors/s in",
    "out_errors_total": "Errors/s out", "dropped_packets_total": "Drops/s",
    "ecn_marked_packets_total": "ECN marked/s", "used_bytes": "Waiting"}


def line_name(labels: Dict[str, str]) -> str:
    return labels.get("port", "") + (f" queue {labels['queue']}" if labels.get("queue") else "")


def changes(found: List[Strip]) -> List[Tuple[float, str, Optional[bool], float]]:
    """[(since when, neighbour, up, how long)], the newest first. up is None
    while nothing was received: it did not come up again after that."""
    out: List[Tuple[float, str, Optional[bool], float]] = []
    for strip in found:
        before = None
        for begin, end, up in strip.parts:
            if before is not None and begin > before:
                out.append((before, strip.name, None, begin - before))
            out.append((begin, strip.name, up, end - begin))
            before = end
    return sorted(out, key=lambda r: (-r[0], tc.natural(r[1])))


def state_text(up: Optional[bool]) -> str:
    return "Nothing received" if up is None else "Up" if up else "Down"


# ─── a chart as marks ────────────────────────────────────────────────────────

class Mark(NamedTuple):
    """kind: "text", "rule", "line", "dot", "up", "down", "key". `at`: x and y
    of its points. `look`: "title", "quiet", "grid", or the number of a line."""
    kind: str
    at: List[Tuple[float, float]]
    look: Any
    text: str = ""
    side: str = "start"         # of a text: "start", "middle", "end"


class Drawing(NamedTuple):
    width: float
    height: float
    marks: List[Mark]
    plot: Tuple[float, float, float, float]     # left, top, right, bottom
    x_of: Callable[[float], float]
    y_of: Callable[[float], float]


CHAR = 6.6          # the width of a letter of 12 pixels, about


def ticks(low: float, high: float, most: int = 4) -> List[float]:
    """Round numbers from below `low` to above `high`"""
    if high <= low:
        high = low + (abs(low) or 1)
    raw = (high - low) / most
    power = 10.0 ** math.floor(math.log10(raw))
    step = next(n * power for n in (1, 2, 2.5, 5, 10) if n * power >= raw * 0.999)
    first, last = math.floor(low / step + 1e-9), math.ceil(high / step - 1e-9)
    return [round(n * step, 12) for n in range(first, max(last, first + 1) + 1)]


def tick_text(value: float, step: float, unit: str) -> str:
    if unit in ("bit/s", "B") or abs(value) >= 1000:
        return tc.scaled(value, "").replace(" ", "") if value else "0"
    digits = max(0, -math.floor(math.log10(step) + 1e-9)) if step else 0
    if digits and round(step * 10 ** digits, 6) % 1:
        digits += 1
    return f"{value:.{digits}f}"


def time_ticks(start: float, end: float, most: int) -> List[Tuple[float, str]]:
    """Whole minutes, hours or days of this computer's clock"""
    span = end - start
    step = next((s for s in (60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400,
                             172800) if span / s <= most), 604800)
    shift = time.localtime(end).tm_gmtoff or 0
    at, found = math.ceil((start + shift) / step) * step - shift, []
    while at <= end:
        day = span > 86400 and not (at + shift) % 86400
        text = time.strftime("%d %b" if day else "%H:%M", time.localtime(at))
        found.append((at, text.lstrip("0") if day else text))
        at += step
    return found


def colours(chart: Chart) -> List[int]:
    return [n if line.colour < 0 else line.colour for n, line in enumerate(chart.lines)]


def draw(chart: Chart, start: float, end: float, step: float, width: float,
         height: float = 190) -> Drawing:
    values = [v for line in chart.lines for _at, v in line.points]
    low, high = min(values, default=0), max(values, default=0)
    if chart.unit == "a second" and not low and not high:       # drops, errors
        return Drawing(width, 26, [
            Mark("text", [(0, 13)], "title", chart.title),
            Mark("text", [(len(chart.title) * CHAR * 1.18 + 14, 13)], "quiet",
                 "none in this time")], (0, 0, 0, 0), lambda at: 0.0, lambda v: 0.0)
    # The power of an optic is near its own value, not near zero.
    own = low < 0 or chart.unit in ("dBm", "°C", "V", "mA")
    y_ticks = ticks(low if own else 0, high if own or high > 0 else 1)
    step_y = y_ticks[1] - y_ticks[0]
    labels = [tick_text(v, step_y, chart.unit) for v in y_ticks]
    left = max(46.0, max(len(t) for t in labels) * CHAR + 12)     # the same one for most
    marks = [Mark("text", [(0, 13)], "title", chart.title),
             Mark("text", [(len(chart.title) * CHAR * 1.18 + 14, 13)], "quiet",
                  ", ".join(filter(None, (chart.unit, chart.note))))]
    top = 26.0
    if len(chart.lines) > 1:            # one line needs no legend
        x = left
        for n, line in zip(colours(chart), chart.lines):
            room = 24 + len(line.name) * CHAR + 16
            if x + room > width and x > left:
                x, top = left, top + 18
            marks += [Mark("key", [(x, top + 5), (x + 16, top + 5)], n),
                      Mark("text", [(x + 22, top + 9)], "text", line.name)]
            x += room
        top += 20
    bottom, right = max(top + 60, height - 22), width - 10

    def x_of(at):
        return left + (at - start) / ((end - start) or 1) * (right - left)

    def y_of(value):
        return bottom - (value - y_ticks[0]) / (y_ticks[-1] - y_ticks[0]) * (bottom - top)
    for value, text in zip(y_ticks, labels):
        marks += [Mark("rule", [(left, y_of(value)), (right, y_of(value))], "grid"),
                  Mark("text", [(left - 6, y_of(value) + 4)], "quiet", text, "end")]
    for at, text in time_ticks(start, end, max(2, int((right - left) / 80))):
        marks.append(Mark("text", [(min(x_of(at), right - 12), bottom + 17)], "quiet", text,
                          "middle"))
    for n, line in zip(colours(chart), chart.lines):
        for part in _whole(line.points, step):
            spots = [(x_of(at), y_of(v)) for at, v in part]
            marks.append(Mark("line" if len(part) > 1 else "dot", spots, n))
    return Drawing(width, bottom + 22, marks, (left, top, right, bottom), x_of, y_of)


def _whole(points: List[Point], step: float) -> List[List[Point]]:
    """Without a value for a while the line is broken, not drawn on."""
    parts: List[List[Point]] = []
    for point in points:
        if parts and point[0] - parts[-1][-1][0] <= 2.5 * step:
            parts[-1].append(point)
        else:
            parts.append([point])
    return parts


def draw_strips(found: List[Strip], start: float, end: float, width: float) -> Drawing:
    left = min(width / 2, max((len(s.name) for s in found), default=0) * CHAR + 16)
    right, y = width - 10, 46.0
    marks = [Mark("text", [(0, 13)], "title", "Up and down"),
             Mark("up", [(left, 20), (left + 14, 30)], "up"),
             Mark("text", [(left + 20, 30)], "text", "Up"),
             Mark("down", [(left + 60, 20), (left + 74, 30)], "down"),
             Mark("text", [(left + 80, 30)], "text", "Down"),
             Mark("text", [(left + 134, 30)], "quiet", "empty: nothing was received")]

    def x_of(at):
        return left + (at - start) / ((end - start) or 1) * (right - left)
    top = y
    for strip in found:
        marks.append(Mark("text", [(0, y + 12)], "text", strip.name))
        marks += [Mark("up" if up else "down", [(max(left, x_of(a)), y), (
            min(right, max(x_of(b), x_of(a) + 2)), y + 14)], "up" if up else "down")
            for a, b, up in strip.parts]
        y += 24
    for at, text in time_ticks(start, end, max(2, int((right - left) / 80))):
        marks.append(Mark("text", [(min(x_of(at), right - 12), y + 10)], "quiet", text, "middle"))
    return Drawing(width, y + 18, marks, (left, top, right, y), x_of, lambda v: v)


def near(chart: Chart, at: float, step: float) -> Tuple[Optional[float], List[Optional[float]]]:
    """(the moment with a value that is nearest, the value of each line then)"""
    moments = {t for line in chart.lines for t, _v in line.points}
    if not moments:
        return None, []
    then = min(moments, key=lambda t: abs(t - at))
    if abs(then - at) > 2.5 * step:
        return None, []
    return then, [next((v for t, v in line.points if t == then), None) for line in chart.lines]


# ─── the files ───────────────────────────────────────────────────────────────

LIGHT = ("#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647")
DARK = ("#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263")
UP, DOWN = "#15803d", "#b91c1c"


def svg(drawing: Drawing, about: str) -> str:
    out = [f'<svg viewBox="0 0 {drawing.width:g} {drawing.height:g}" width="{drawing.width:g}" '
           f'height="{drawing.height:g}" role="img" aria-label="{html.escape(about)}">']
    for mark in drawing.marks:
        (x, y), (x2, y2) = mark.at[0], mark.at[-1]
        if mark.kind == "text" and mark.text:
            out.append(f'<text x="{x:.1f}" y="{y:.1f}" class="{mark.look}" '
                       f'text-anchor="{mark.side}">{html.escape(mark.text)}</text>')
        elif mark.kind in ("rule", "key"):
            colour = "#e5e7eb" if mark.kind == "rule" else LIGHT[mark.look]
            out.append(f'<line x1="{x:.1f}" y1="{y:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                       f'stroke="{colour}" stroke-width="{1 if mark.kind == "rule" else 2}"/>')
        elif mark.kind == "line":
            spots = " ".join(f"{a:.1f},{b:.1f}" for a, b in mark.at)
            out.append(f'<polyline points="{spots}" fill="none" stroke="{LIGHT[mark.look]}" '
                       'stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>')
        elif mark.kind == "dot":
            out.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4" fill="{LIGHT[mark.look]}"/>')
        elif mark.kind in ("up", "down"):
            out.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{max(1, x2 - x):.1f}" '
                       f'height="{y2 - y:.1f}" rx="2" fill="{UP if mark.kind == "up" else DOWN}"/>')
    return "".join(out) + "</svg>"


def file_name(switch: str, end: str = "html") -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", switch).strip("-.") or "switch"
    return f"netgen-telemetry-{name[:60]}-{time.strftime('%Y%m%d-%H%M')}.{end}"


def _stamp(at: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at))


def csv_file(history: History) -> str:
    """Every value at every moment, one in a line: a spreadsheet can filter it."""
    out = io.StringIO()
    write = csv.writer(out)
    write.writerow(["Time", "Port", "Queue", "Neighbour", "Part", "What", "Value", "Unit",
                    "Name in the database"])
    rows = []
    for one in history.series:
        labels, name = one["labels"], one["name"]
        load = name.endswith("_bytes_total")
        unit = "bit/s" if load else "a second" if name.endswith("_total") else \
            "1 is up, 0 is down" if name.endswith("_up") else \
            next((u for end, u in tc._UNITS if name.endswith(end)), "")
        what = tc.value_name(name).replace("bytes", "load") if load else tc.value_name(name)
        beside = " ".join(filter(None, (labels.get("protocol"), labels.get("neighbor"))))
        part = tc.where_text(name, {k: v for k, v in labels.items() if k not in (
            "port", "queue", "protocol", "neighbor")})
        for at, value in one["points"]:
            rows.append((at, labels.get("port", ""), labels.get("queue", ""), beside, part, what,
                         f"{value * (8 if load else 1):.10g}", unit, name))
    rows.sort(key=lambda r: (r[0], tc.natural(r[1]), r[8], r[2:5]))
    for row in rows:
        write.writerow([_stamp(row[0]), *(_plain(cell) for cell in row[1:])])
    return out.getvalue()


def _plain(cell: str) -> str:
    """A spreadsheet would run a text that begins like a formula. The names
    come from the devices in the network."""
    return "'" + cell if cell.startswith(("=", "+", "@", "\t", "\r")) or (
        cell.startswith("-") and not re.fullmatch(r"-[\d.e+-]+", cell)) else cell


_STYLE = """svg{display:block;width:100%;height:auto;margin:6px 0 14px}svg text{font-size:12px;
fill:#374151}svg text.title{font-size:14px;font-weight:600;fill:#111827}svg text.quiet{fill:#6b7280}
.bad{color:#b42318;font-weight:600}.good{color:#166534;font-weight:600}details{margin:6px 0 18px}
summary{cursor:pointer;color:#374151}.chart{position:relative}.tip{position:absolute;display:none;
pointer-events:none;background:#fff;border:1px solid #cbd5e1;border-radius:6px;padding:6px 10px;
font-size:12px;box-shadow:0 2px 8px #0002;white-space:nowrap}.tip b{font-size:13px}.tip i{display:
inline-block;width:14px;height:2px;margin-right:6px;vertical-align:middle}.cross{position:absolute;
display:none;width:1px;background:#6b7280;pointer-events:none}.scroll{max-height:420px;
overflow:auto}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
@media print{details,.scroll{max-height:none;overflow:visible}h2{break-after:avoid}.chart{
break-inside:avoid}}"""
# What is under the pointer. The numbers are in the tables below as well.
_HOVER = """document.querySelectorAll('.chart').forEach(function(box){
var d=JSON.parse(box.dataset.values),svg=box.querySelector('svg'),tip=box.querySelector('.tip'),
cross=box.querySelector('.cross');
box.addEventListener('pointerleave',function(){tip.style.display=cross.style.display='none'});
box.addEventListener('pointermove',function(e){var r=svg.getBoundingClientRect(),k=r.width/d.width,
o=box.getBoundingClientRect(),x=(e.clientX-r.left)/k,best=null;
d.rows.forEach(function(w){if(!best||Math.abs(w[0]-x)<Math.abs(best[0]-x))best=w});
if(!best||x<d.left-8||x>d.right+8){tip.style.display=cross.style.display='none';return}
tip.textContent='';var t=document.createElement('div');t.textContent=best[1];tip.appendChild(t);
d.names.forEach(function(n,i){if(best[2][i]===null)return;var l=document.createElement('div'),
c=document.createElement('i'),b=document.createElement('b');c.style.background=d.colours[i];
b.textContent=best[2][i];l.appendChild(c);l.appendChild(b);
l.appendChild(document.createTextNode(' '+n));tip.appendChild(l)});
var at=r.left-o.left+best[0]*k;cross.style.cssText='display:block;left:'+at+'px;top:'+
(r.top-o.top+d.top*k)+'px;height:'+(d.bottom-d.top)*k+'px';tip.style.display='block';
tip.style.top=(r.top-o.top+d.top*k)+'px';
tip.style.left=Math.max(0,at+12+tip.offsetWidth>o.width?at-12-tip.offsetWidth:at+12)+'px'})});"""


def _chart_html(chart: Chart, history: History) -> str:
    drawing = draw(chart, history.start, history.end, history.step, 1040, 210)
    span, rows = history.end - history.start, []
    moments = sorted({at for line in chart.lines for at, _v in line.points})
    values = [dict(line.points) for line in chart.lines]
    for at in moments:
        rows.append([round(drawing.x_of(at), 1), tc.clock(at, span), [
            None if at not in v else rate_text(v[at], chart.unit)
            + (f" {chart.unit}" if chart.unit not in ("bit/s", "B", "a second", "") else "")
            for v in values]])
    left, top, right, bottom = drawing.plot
    about = json.dumps({
        "width": drawing.width, "left": left, "right": right, "top": top, "bottom": bottom,
        "names": [line.name for line in chart.lines], "colours": [LIGHT[n] for n in colours(chart)],
        "rows": rows}, ensure_ascii=False)
    return (f'<div class="chart" data-values="{html.escape(about)}">'
            f'{svg(drawing, f"{chart.title}, {chart.unit}")}<div class="cross"></div>'
            '<div class="tip"></div></div>')


def _table_html(heads: Sequence[str], rows: Iterable[Sequence[Any]], numbers: int = 99) -> str:
    """`numbers`: from which column on the cells are numbers"""
    def cell(tag, n, text):
        return f"<{tag}{' class=n' if n >= numbers else ''}>{html.escape(str(text))}</{tag}>"
    return ("<table><tr>" + "".join(cell("th", n, h) for n, h in enumerate(heads)) + "</tr>"
            + "".join("<tr>" + "".join(cell("td", n, c) for n, c in enumerate(row)) + "</tr>"
                      for row in rows) + "</table>")


def _over_time_html(history: History, kind: str, only: Optional[List[str]] = None) -> str:
    span = history.end - history.start
    heads, units, rows = table(history, kind, only)
    whose = [] if only else ["Queue"]
    return ("<details><summary>These values as a table</summary><div class=scroll>" + _table_html(
        ["Time", *whose, *heads], [
            [tc.clock(at, span), *([name] if whose else []),
             *(rate_text(v, u) for v, u in zip(values, units))] for at, name, values in rows],
        1 + len(whose)) + "</div></details>")


def report_html(switch: str, address: str, latest: Dict[str, Any], history: History,
                note: str, made: str, ahead: float = 0.0) -> str:
    """The report of a switch as one file: how it is now, and the values of the
    chosen time as charts and tables. `ahead`: how much the clock of this
    computer is ahead of that of the server."""
    def e(text):
        return html.escape(str(text))
    now, span = tc.overview(latest), history.end - history.start
    good = now.level == "good"
    title = f"Telemetry of {switch}"
    out = [tc._FILE.format(title=e(title)).replace("</style>", _STYLE + "</style>"),
           f"<h1>{e(title)}</h1><p class=when>{e(address)} · {e(_stamp(history.start))} to "
           f"{e(_stamp(history.end))}</p>"]
    if now.text:
        out.append(f"<p class='{'good' if good else 'bad'}'>{'●' if good else '■'} "
                   f"{e(now.text)}.</p>")
    if note:
        out.append(f"<p>{e(note)}</p>")

    def when(at):
        return tc.clock(at + ahead) if at else "—"
    ports = [p for p in now.ports if p.busy]
    if ports:
        out += ["<h2>Ports now</h2>", _table_html(
            ["Port", "State", "Connected to", "Speed", "In", "Out", "Drops", "Errors", "Time"],
            [[p.port, "—" if p.up is None else "Up" if p.up else "Down", p.beside,
              tc.speed_text(p.speed) or "—", tc.scaled(p.in_bits, "bit/s"),
              tc.scaled(p.out_bits, "bit/s"), tc.number_text(p.drops), tc.number_text(p.errors),
              when(p.at)] for p in ports], 3)]
        charts = all_charts(history, "ports", [p.port for p in ports])
        if charts:
            out += ["<h2>All ports over time</h2>", *(_chart_html(c, history) for c in charts)]
    found = strips(history)
    if now.neighbors or found:
        out += ["<h2>Neighbours</h2>", _table_html(["Protocol", "Neighbour", "State", "Time"], [
            [n.protocol, n.neighbor, "Up" if n.up else "Down", when(n.at)] for n in now.neighbors])]
        if found:
            out += [svg(draw_strips(found, history.start, history.end, 1040),
                        "Neighbours over time"),
                    "<details><summary>These changes as a table</summary><div class=scroll>",
                    _table_html(["Since", "Neighbour", "State", "For"], [
                        [tc.clock(at, span), name, state_text(up), tc.span_text(lasts)]
                        for at, name, up, lasts in changes(found)]), "</div></details>"]
    busiest = sorted(ports, key=lambda p: -((p.in_bits or 0) + (p.out_bits or 0)))[:MOST_PORTS]
    if len(ports) > len(busiest):
        out.append(f"<p>Below are the {MOST_PORTS} busiest of {len(ports)} ports. The table for "
                   "Excel has all of them.</p>")
    for port in [p for p in ports if p in busiest]:
        charts = port_charts(history, port.port)
        if charts:
            out += [f"<h2>{e(port.port)}{e(f', to {port.beside}' if port.beside else '')}</h2>",
                    *(_chart_html(c, history) for c in charts),
                    _over_time_html(history, "ports", [port.port])]
    queues = all_charts(history, "queues")
    if queues:
        out += ["<h2>Queues over time</h2>", *(_chart_html(c, history) for c in queues),
                _over_time_html(history, "queues")]
    rows = tc.value_rows(latest, ahead)
    out += [f"<h2>All values now</h2><details><summary>{len(rows)} values</summary>"
            "<div class=scroll>",
            _table_html(["What", "Where", "Value", "Per second", "Time", "Name in the database"],
                        rows), "</div></details>",
            f"<p class=when>{e(made)}</p><script>{_HOVER}</script></body></html>\n"]
    return "".join(out)
