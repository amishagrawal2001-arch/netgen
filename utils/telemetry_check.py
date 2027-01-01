"""Is the telemetry of a switch right?

A collector has to believe what a switch says. netgen knows better: it has sent
and received the packets of a test itself. check() compares the two, looks for
values that did not come, and keeps the results, so that the next check, for
example after a new software of the switch, has the last one next to it.

How fast a switch reports a change is measured in utils/telemetry_speed.py.
"""
from __future__ import annotations

import json
import math
import re
import threading
import time
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from utils import telemetry_report
from utils.telemetry_report import Node, Report, _and, _any_of, _n, _quoted, _span

KEEP = 20               # results of a switch
LATE = 10.0             # seconds
SAME_TEST = 5.0         # seconds between two ends of the same test
SPEED_COUNTS = 86400    # seconds: a check has the speed that was measured so long before
_IN, _OUT = "switch_port_in_packets_total", "switch_port_out_packets_total"
_LOCK = threading.Lock()


def row(key: str, name: str, expected: str, reported: str, result: str, level: str = "ok",
        note: str = "") -> Dict[str, str]:
    """`level`: "ok", "bad", "warn" (can't be judged) or "" (was not done)"""
    return {"key": key, "name": name, "expected": expected, "reported": reported,
            "result": result, "level": level, "note": note}


def software_of(about: Any) -> str:
    """The version in what a switch says of itself over LLDP, or "" """
    found = re.search(r"(?:\bJUNOS|\b[Vv]ersion:?|\bSoftware|\bSRLinux-v)\s*"
                      r"((?:SONiC\.)?\d[\w.()\-]*)", str(about or ""))
    return found[1].rstrip(".-")[:60] if found else ""


class _Check:
    """The rows for one switch on the way of a test"""

    def __init__(self, made: Report, node: Node, now: float):
        self.now = now
        self.made, self.node = made, node
        here = next(n for n, layer in enumerate(made.layers) if node in layer)
        self.alone = len(made.layers[here]) == 1
        self.first, self.last = here == 0, here == len(made.layers) - 1
        self.packets = made.unit == "packets"
        self.arrived = None if made.received is None else made.received + made.too_slow
        # When the values of the test came: a switch can send them late.
        self.since = made.began + self._late_at(made.times[node.name][0])
        self.until = made.times[node.name][1] if made.runs else \
            made.ended + self._late_at(made.times[node.name][1])
        self.no_start = f"No values of {node.shown} from before the test are stored." \
            if node.name in made.counters.nothing_before else ""
        # How the two counts of netgen can differ from one that is right.
        self.more = made.slack
        self.fewer = made.sent / 1e6

    def rows(self) -> List[Dict[str, str]]:
        out = []
        if not self.made.runs:
            out += [self.count("in"), self.count("out"), self.size(), self.drops()]
        return [r for r in out + [self.complete(), self.in_time()] if r]

    def _late_at(self, at: float) -> float:
        late = [value for labels, value in self.made.telemetry.query(
            f"switch_seen_late_seconds{{switch={_quoted(self.node.name)}}}", at)
            if labels.get("part") == "counts"]
        return late[0] if late and late[0] > telemetry_report.AFTER else 0.0

    def _counted(self, way: str) -> Optional[float]:
        return self.made.counters.of(_IN if way == "in" else _OUT, self.node.name,
                                     self.node.into if way == "in" else self.node.out)

    def _true(self, way: str) -> Tuple[float, float]:
        """Between which two numbers the right count is"""
        sent, least = float(self.made.sent), float(self.arrived or 0)
        if way == "in" and self.first:
            return sent, sent
        if way == "out" and self.last and self.arrived is not None:
            return least, least
        return (least if self.alone else 0.0), sent

    def _where(self, ports) -> str:
        return f"port {next(iter(ports))}" if len(ports) == 1 else f"{len(ports)} ports"

    def _cleared(self, ports) -> List[str]:
        return [p for p in sorted(ports) if (self.node.name, p) in self.made.counters.cleared]

    def count(self, way: str) -> Optional[Dict[str, str]]:
        """What the port counted, against what netgen has sent or received"""
        ports = self.node.into if way == "in" else self.node.out
        name = f"Right count, {way}"
        if not ports:
            return None
        where = self._where(ports)
        if not self.packets:
            return row(f"count_{way}", name, f"{_n(self.made.sent)} messages", "", "Not comparable",
                       "", "netgen counts the messages of this stream, the switch its packets.")
        low, high = self._true(way)
        whose = ("sent into" if way == "in" and self.first else
                 f"received by {self.made.receiver} from" if way == "out" and low == high and self.last
                 else "through")
        expected = (f"{_n(high)} packets {whose} {where}" if low == high else
                    f"{_n(low)} to {_n(high)} packets {whose} {where}")
        count = self._counted(way)
        if count is None:
            gone = self._cleared(ports)
            if self.no_start and not gone:
                return row(f"count_{way}", name, expected, "", "Not known", "warn", self.no_start)
            return row(f"count_{way}", name, expected, "", "Not known" if gone else "Not reported",
                       "warn", f"The counters of port {_and(gone)} were cleared during the test."
                       if gone else f"No count of {where} is stored for this test.")
        reported = f"{_n(count)}"
        if count > high + self.more:
            note = ("Other traffic used this port too, or the switch counts too much."
                    if way == "in" or not self.last or self.made.sent < count - self.more else
                    f"They left the switch and did not arrive at {self.made.receiver}, or it is "
                    "other traffic.")
            return row(f"count_{way}", name, expected, reported, f"{_n(count - high)} more", "warn",
                       note)
        if count < low - self.fewer:
            lost = way == "in" and self.first and not (
                self.arrived is not None and count < self.arrived - self.fewer)
            return row(f"count_{way}", name, expected, reported, f"{_n(low - count)} fewer",
                       "warn" if lost else "bad",
                       (f"They did not arrive at {self.made.receiver} either, so they may be lost "
                        f"on the way into {self.node.shown}." if self.arrived is not None else
                        "They may be lost on the way there: " + (
                            "who received them did not count."
                            if self.made.body["to"].get("port") else
                            "the stream has no port that receives."))
                       if lost else f"More packets went through {self.node.shown} than it counted.")
        return row(f"count_{way}", name, expected, reported, "Same" if low == high else "Fits")

    def size(self) -> Optional[Dict[str, str]]:
        """Its bytes, by the size of a packet. Inside of a network the packets
        can be packed into others, so only where they come from a server."""
        made = self.made
        if not self.packets or not self.first or not self.node.into or not made.sent:
            return None
        sizes = [(s["sent"], s.get("frame_size")) for s in made.streams if s["sent"]]
        if not all(isinstance(size, (int, float)) and size > 0 for _sent, size in sizes):
            return None
        size = sum(sent * size for sent, size in sizes) / made.sent
        count, name = self._counted("in"), "Right bytes"
        octets = made.counters.of("switch_port_in_bytes_total", self.node.name, self.node.into)
        expected = f"{size:,.0f} bytes a packet" + (
            "" if all(s.get("same_size") for s in made.streams) else " on average")
        if not count or octets is None:
            return row("bytes", name, expected, "", "Not reported", "warn",
                       "No bytes of this port are stored for this test.") if count else None
        if count > made.sent + self.more:
            return None         # other packets have other sizes
        each = octets / count
        # With or without the checksum and a VLAN tag; and others are in between.
        room = 8.5 + 1500 * max(0.0, count - made.sent) / count + (
            0 if all(s.get("same_size") for s in made.streams) else size * 0.02)
        reported = f"{each:,.0f} bytes a packet"
        if abs(each - size) <= room:
            return row("bytes", name, expected, reported, "Same", note="" if abs(each - size) < 1 else
                       "With or without the checksum: every maker counts that in its own way."
                       if all(s.get("same_size") for s in made.streams) else "")
        return row("bytes", name, expected, reported,
                   f"{_n(abs(each - size))} {'more' if each > size else 'fewer'}", "bad",
                   "Rates in bit/s from this switch are wrong by as much.")

    def drops(self) -> Optional[Dict[str, str]]:
        """What it dropped, against what is missing behind it"""
        made, node, name = self.made, self.node, "Right drops"
        if not self.packets or not node.into or not node.out:
            return None
        into, out = self._counted("in"), self._counted("out")
        fits = into is not None and out is not None and self.alone and \
            into <= made.sent + self.more and out <= into + self.more
        lost = None if self.arrived is None else max(0.0, made.sent - self.arrived)
        if lost is not None and lost <= self.fewer:
            true = 0.0
        elif lost is not None and len(made.nodes) == 1 and (
                not fits or abs(into - out - lost) <= self.more):
            true = lost
        elif fits:
            true = into - out if into - out > self.more else 0.0
        else:
            return None
        expected = f"{_n(true)} packets lost in it" if true else "No packet lost in it"
        if not made.has_drops(node) and self.no_start:
            return row("drops", name, expected, "", "Not known", "warn", self.no_start)
        if not made.has_drops(node):
            return row("drops", name, expected, "", "Not reported", "warn",
                       f"{node.shown} sends no drops of these ports.")
        found = made.dropped(node)
        reported = sum(count for count, _port, _queue in found)
        where = {(f"queue {queue}" if queue else f"port {port}") for _c, port, queue in found}
        text = f"{_n(reported)} dropped" + (f" in {where.pop()}" if len(where) == 1 else "")
        others = self._two_counts()
        if 0 < true <= self.more and abs(reported - true) > self.fewer:
            return row("drops", name, f"{_n(true)} packets lost on the way", text, "Not sure", "warn",
                       "So few can also be lost on a cable or in a server.")
        if abs(reported - true) <= self.more:
            return row("drops", name, expected, text, "Same", note=others)
        if reported > true:
            return row("drops", name, expected, text, f"{_n(reported - true)} more", "warn",
                       f"Other packets were dropped there too, or it counts too much. {others}".strip())
        return row("drops", name, expected, text, f"{_n(true - reported)} fewer", "bad",
                   f"{node.shown} lost them without a word. {others}".strip())

    def _two_counts(self) -> str:
        """Some switches count the drops of a port and of its queues"""
        parts = self.made.counters.parts
        for port in sorted(self.node.out):
            queues = sum(v for v, _p, _q in parts("switch_queue_dropped_packets_total",
                                                  self.node.name, {port}))
            whole = sum(v for v, _p, _q in parts("switch_port_out_discards_total",
                                                 self.node.name, {port}))
            if queues and whole and abs(queues - whole) > max(self.more, queues / 100):
                return (f"Its counters differ: {_n(queues)} in the queues of port {port}, "
                        f"{_n(whole)} for the port.")
        return ""

    # ------------------------------------------------------- did all values come

    def complete(self) -> Dict[str, str]:
        every = max(1, int(self.node.switch.get("every") or 10))
        name, often = "Complete", f"one every {every} s"
        if self.until - self.since < 2 * every:
            return row("complete", name, often.capitalize(), "", "Test too short", "",
                       f"It takes a test of at least {_span(2 * every)} to see whether values are "
                       "missing.")
        found = [(port, came(self.made.telemetry, self.node.name, port, self.since, self.until, every,
                             self.now))
                 for port in sorted(self.node.into | self.node.out)]
        found = [(port, one) for port, one in found if one is not None]
        if not found:
            return row("complete", name, often.capitalize(), "", "Not counted", "",
                       "netgen counts the values since this version. Repeat the test to see it.")
        if any(one.again for _port, one in found):
            return row("complete", name, often.capitalize(), "", "Not known", "warn",
                       "The collector was started again during the test.")
        port, worst = max(found, key=lambda f: len(f[1].missing))
        expected = f"{_n(worst.count + len(worst.missing))} values, {often}"
        if not worst.missing:
            return row("complete", name, expected, _n(worst.count), "All came")
        times = [_span(at - self.since) for at in worst.missing]
        # Of several values in one round of the database, the times are a guess.
        about = "about " if every < self.made.telemetry.SCRAPE else ""
        when = f"at {about}{_and(times)}" if len(times) <= 3 else \
            f"between {about}{times[0]} and {times[-1]}"
        note = f"Counted for port {port}."
        if len(times) > 3 and len(times) > worst.count / 4:
            pace = (self.until - self.since) / max(1, worst.count)
            note += f" One came about every {pace:.0f} s: that may be as fast as this switch can."
        return row("complete", name, expected, _n(worst.count), f"{_n(len(times))} missing, {when}",
                   "bad", note)

    def in_time(self) -> Optional[Dict[str, str]]:
        every = int(self.node.switch.get("every") or 10)
        window = f"{max(30, int(self.until - self.since) + 1)}s"
        late = [value for labels, value in self.made.telemetry.query(
            f"max_over_time(switch_seen_late_seconds{{switch={_quoted(self.node.name)}}}[{window}])",
            self.until) if labels.get("part") in ("counts", None)]
        if not late:
            return None
        most, limit = max(late), max(LATE, every)
        expected = f"Each value within {_span(limit)}"
        if most <= limit:
            return row("in_time", "In time", expected, f"At most {most:.0f} s late" if most >= 1 else
                       "None was late", "In time")
        return row("in_time", "In time", expected, f"Up to {_span(most)} late", "Too late", "bad",
                   "The switch sends its values more slowly than they are asked for. Choose a longer "
                   "time between two values, or less data: Edit….")


class Came(NamedTuple):
    """The values of a port in the time of a test"""
    count: int
    missing: List[float]        # when each of those should have come that did not
    again: bool = False         # the collector was started again meanwhile


def came(telemetry, switch: str, port: str, since: float, until: float, every: float,
         now: Optional[float] = None) -> Optional[Came]:
    """None when that was not counted yet. The collector has counted every
    value, and noted when it came, so it does not matter how often it was asked."""
    step = max(telemetry.SCRAPE, (until - since) / 5000)
    which = f"{{switch={_quoted(switch)}, port={_quoted(port)}}}"

    def over_time(name: str) -> Dict[float, float]:
        found = telemetry.query_range(f"{name}{which}", since - 2 * every - step,
                                      until + 2 * step, step)
        return dict(found[0][1]) if found else {}
    numbers = over_time("switch_seen_updates_total")
    times = over_time("switch_seen_updated_time_seconds")
    points: List[Tuple[float, float]] = []      # (when it came, its number)
    for at in sorted(numbers.keys() & times.keys()):
        if not points or numbers[at] != points[-1][1]:
            points.append((times[at], numbers[at]))
    if not points:
        return None
    if any(b[1] < a[1] for a, b in zip(points, points[1:])):
        return Came(0, [], True)
    # Prometheus sees only the last value of each round, so what came between
    # two of these points is known by their numbers, not by its times.
    first = next((n for n, p in enumerate(points) if p[0] >= since), len(points))
    chain = points[max(0, first - 1):]
    if first == 0 or points[first - 1][0] < since - 1.5 * every - step:
        # Some switches send a counter only when it changes: that nothing came
        # before the test says nothing. The values are as if one was due then.
        if first == len(points):
            chain = [(since, 0.0)]
        else:
            at, number = points[first]
            due = max(1, math.ceil((at - since) / every))
            chain = [(at - due * every, points[first - 1][1] if first else
                      0.0 if number <= due + 1 else number - due), *points[first:]]
    count, missing = 0, []
    for (a, one), (b, other) in zip(chain, chain[1:]):
        if a > until:
            break
        got = int(other - one)
        due = max(got, round((b - a) / every))
        times = [a + (b - a) * n / due for n in range(1, due + 1)]
        gone = {round(n * due / (due - got + 1)) - 1 for n in range(1, due - got + 1)}
        count += sum(since <= t <= until for n, t in enumerate(times) if n not in gone)
        missing += [t for n, t in enumerate(times) if n in gone and since <= t <= until]
    last = chain[-1][0]
    if until - last > 1.5 * every + step:       # it says nothing any more
        # The newest can have come, and is not in the database yet.
        end = until if now is None else min(until, now - step)
        missing += [last + every * n for n in range(1, int((end - last) / every) + 1)]
    return Came(count, missing)


# ─── the whole check ─────────────────────────────────────────────────────────

def _verdict(name: str, rows: List[Dict[str, str]], runs: bool) -> Tuple[str, str]:
    bad = [r["name"] for r in rows if r["level"] == "bad"]
    open_ = [r["name"] for r in rows if r["level"] == "warn"]
    good = sum(r["level"] == "ok" for r in rows)
    if bad:
        return (f"{len(bad)} of {len(rows)} checks failed: {_and(bad)}."
                if len(rows) > 1 else f"{bad[0]} failed."), "bad"
    still = " The test still runs: its counts are compared when it has ended." if runs else ""
    if not good:
        return f"Nothing could be judged.{still}", "" if runs else "warn"
    text = f"The telemetry of {name} passed " + (
        "this check" if good == 1 else f"all {good} checks") + "."
    if open_:
        text = (f"No check failed. {_and(open_)} can't be judged.")
    return text + still, "warn" if open_ else "ok"


def check(body: Dict[str, Any], switch: Dict[str, Any], telemetry, now: Optional[float] = None,
          keep: bool = True) -> Dict[str, Any]:
    """`body`: that of a report, with "title" (of the test) and "about" (what
    the switch says of itself). {"state", "text", "level", "rows", …}; or
    "waiting" like a report."""
    made = telemetry_report.measured(body, telemetry, now)
    if isinstance(made, dict):
        return made
    now = time.time() if now is None else now
    node = next((n for n in made.nodes if n.switch and n.switch["id"] == switch["id"]), None)
    if node is None or not node.into | node.out:
        ways = _and([n.shown for n in made.nodes]) if made.nodes else ""
        return {"state": "ready", "rows": [], "level": "", "elsewhere": True, "runs": made.runs, "text": (
            f"This test did not go through {switch['name']}" + (f", but through {ways}." if ways else ".")
            if node is None and not made.way["why"] else
            f"It is not known whether this test went through {switch['name']}. {made.way['why']}".strip())}
    title = str(body.get("title") or _and([str(s.get("name") or "?") for s in made.streams]))[:200]
    software = _software(telemetry, switch, title, made.ended, str(body.get("about") or ""), now)
    rows = _Check(made, node, now).rows()
    speed = _last_speed(telemetry, switch["id"], software, now)
    if speed:
        rows.append(speed["row"])
    text, level = _verdict(switch["name"], rows, made.runs)
    beside = [str(b) for b in body.get("beside") or ()]
    notes = [f"Other streams used the same ports: {', '.join(beside[:8])}. The switch counts them "
             "too."] if beside else []
    if made.way.get("open"):
        notes.append(made.way["why"])
    answer = {"state": "ready", "runs": made.runs, "text": text, "level": level, "rows": rows,
              "software": software, "notes": notes, "ended": made.ended}
    if keep and not made.runs:
        keep_result(telemetry, switch["id"], {
            "at": now, "ended": made.ended, "software": software, "text": text, "level": level,
            "test": title, "rows": rows})
    return answer


def _same(result: Dict[str, Any], test: str, ended: float) -> bool:
    return result["test"] == test and abs(result["ended"] - ended) <= SAME_TEST


def _software(telemetry, switch: Dict[str, Any], test: str, ended: float, about: str,
              now: float) -> str:
    """What the switch ran in the test. What it says now can be a newer one."""
    for one in (_read(telemetry).get(switch["id"]) or {}).get("results") or ():
        if _same(one, test, ended):
            return one.get("software") or ""
    then = software_of(about_of(telemetry, switch["name"], ended))
    if then or not about:
        return then
    since = int(now - ended)
    started_again = since > 0 and any(value for _labels, value in telemetry.query(
        f"resets(switch_port_in_packets_total{{switch={_quoted(switch['name'])}}}[{since}s])", now))
    return "" if started_again else software_of(about)


def about_of(telemetry, name: str, at: Optional[float] = None) -> str:
    """What its neighbours have heard from it"""
    try:
        for labels, _value in telemetry.query(
                f"last_over_time(switch_neighbor_info{{neighbor=~{_any_of([name])}}}[1h])", at):
            if labels.get("neighbor_about"):
                return labels["neighbor_about"]
    except telemetry.NotThere:
        pass
    return ""


# ─── what is kept ────────────────────────────────────────────────────────────

def _file(telemetry) -> str:
    return telemetry._path(telemetry.DATA, "checks.json")


def _read(telemetry) -> Dict[str, Any]:
    try:
        with open(_file(telemetry), encoding="utf-8") as f:
            said = json.load(f)
        return said if isinstance(said, dict) else {}
    except (OSError, ValueError):
        return {}


def _change(telemetry, switch_id: str, how) -> None:
    with _LOCK:
        known = {s["id"] for s in telemetry.settings()["switches"]}
        kept = {k: v for k, v in _read(telemetry).items() if k in known}
        how(kept.setdefault(switch_id, {}))
        telemetry._write(_file(telemetry), json.dumps(kept, ensure_ascii=False, indent=1) + "\n")


def keep_result(telemetry, switch_id: str, result: Dict[str, Any]) -> None:
    """A test that was checked before gets the new result instead."""
    def how(mine):
        others = [r for r in mine.get("results") or ()
                  if not _same(r, result["test"], result["ended"])]
        mine["results"] = sorted([*others, result], key=lambda r: r["ended"])[-KEEP:]
    _change(telemetry, switch_id, how)


def keep_speed(telemetry, switch_id: str, speed: Dict[str, Any]) -> None:
    def how(mine):
        mine["speeds"] = [*(mine.get("speeds") or ()), speed][-KEEP:]
    _change(telemetry, switch_id, how)


def _last_speed(telemetry, switch_id: str, software: str, now: float) -> Optional[Dict[str, Any]]:
    """The newest one, if it is of these days and of this software"""
    for one in reversed((_read(telemetry).get(switch_id) or {}).get("speeds") or ()):
        return one if now - one["at"] < SPEED_COUNTS and (
            not software or not one.get("software") or one["software"] == software) else None
    return None


def kept(telemetry, switch: Dict[str, Any]) -> Dict[str, Any]:
    """The results of before, the newest first, and the BGP neighbours that the
    switch has now: [{"neighbor", "up"}]"""
    mine = _read(telemetry).get(switch["id"]) or {}
    sessions = []
    try:
        sessions = [{"neighbor": labels.get("neighbor", ""), "up": value == 1} for labels, value in
                    telemetry.query(f"switch_session_up{{switch={_quoted(switch['name'])}, "
                                    'protocol="BGP"}')]
    except telemetry.NotThere:
        pass
    return {"results": list(reversed(mine.get("results") or ())),
            "speeds": list(reversed(mine.get("speeds") or ())), "sessions": sessions,
            "asks_for_sessions": "sessions" in (switch.get("data") or ()), "now": time.time()}
