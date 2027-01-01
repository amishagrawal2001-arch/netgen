"""Where the packets of a test were lost: the counts of netgen at both ends, and
in between those of the switches, which the telemetry database has.

report() gets from the client what netgen knows of the stream, finds the way
through the switches by LLDP, and compares how many packets went into and came
out of each. It says what is not measured, and places nothing by guessing.

The clocks of the servers can differ. So the client sends how many seconds ago
the stream began and ended by the clock of its server, and all else here is in
the clock of the collector.
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional, Tuple, Union

from utils.telemetry_client import is_switch
from utils.telemetry_gnmi import Wrong
from utils.telemetry_metrics import seconds_of

BEFORE = 1.0        # seconds before the start: the first packets must not be missed
AFTER = 2.0         # more than a counter needs to get into the database
LATEST = 900.0      # so long for a switch that sends its values late
_MANAGEMENT = re.compile(r"^(re\d+:|em\d|fxp\d|me\d|mgmt|management|ma\d|eth0$)", re.I)
_DROPS = ("switch_queue_dropped_packets_total", "switch_port_out_discards_total",
          "switch_port_in_discards_total")


def _n(number: float) -> str:
    return f"{int(round(number)):,}"


def _span(seconds: float) -> str:
    """"3 min 20 s" """
    s = max(0, int(round(seconds)))
    parts = [(s // 3600, "h"), (s % 3600 // 60, "min"), (s % 60, "s")]
    return " ".join(f"{n} {unit}" for n, unit in parts if n) or "0 s"


def _and(names: List[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _quoted(text: str) -> str:
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "") + '"'


def _any_of(names) -> str:
    """For =~ in a query"""
    return _quoted("|".join(re.sub(r"([.^$*+?()\[\]{}|\\])", r"\\\1", n) for n in sorted(names)))


def _same(one: str, other: str) -> bool:
    """Is it the same device? One side can have the domain in its name."""
    one, other = str(one or "").lower(), str(other or "").lower()
    return bool(one and other) and (one == other or one.split(".")[0] == other.split(".")[0]
                                    and not one.replace(".", "").isdigit())


# ─── what a server knows of its streams ──────────────────────────────────────

_PRIVATE = re.compile(r"ticket|token|password|secret|_id$|^tg_|elsewhere|received_on", re.I)


def settings_of(config: Any, before: str = "") -> Dict[str, Any]:
    """{"ipv4.ipv4_source": "10.0.0.1", …} of the settings of a stream, for
    the file of a report."""
    out: Dict[str, Any] = {}
    for key, value in (config.items() if isinstance(config, dict) else ()):
        if _PRIVATE.search(str(key)) or value in (None, "", [], {}):
            continue
        if isinstance(value, dict):
            out.update(settings_of(value, f"{before}{key}."))
        elif isinstance(value, (str, int, float, bool)):
            out[f"{before}{key}"] = value if not isinstance(value, str) else value[:300]
    return out


def _same_size(config: Dict[str, Any]) -> bool:
    """Whether all its frames have one size. Else frame_size is their mean."""
    chosen = config.get("protocol_selection")
    kind = (chosen if isinstance(chosen, dict) else {}).get("frame_type") or config.get("frame_type")
    return str(kind or "Fixed") == "Fixed"


def facts_of(rows: List[Tuple[Dict[str, Any], Any]], now: Optional[float] = None
             ) -> List[Dict[str, Any]]:
    """The streams as the client needs them for a report, the newest first.
    Times are in seconds before now: no clock of another server is needed."""
    now = time.time() if now is None else now
    out = []
    for row, config in rows:
        began = seconds_of(row.get("started_at"))
        if began is None:
            continue
        runs = row.get("status") == "Running"
        ended = None if runs else seconds_of(row.get("stopped_at") or row.get("updated_at"))
        config = config if isinstance(config, dict) else {}
        rdma = row.get("engine") == "rdma"
        there = config.get("received_on") or {}
        to = there.get("interface") or row.get("rx_interface") or ""
        out.append({
            "id": row.get("stream_id"), "name": row.get("stream_name") or row.get("stream_id"),
            "port": row.get("interface"), "runs": runs,
            # A stream that nobody counts names its own port as the receiver.
            "to_port": "" if to == row.get("interface") and not there else to,
            "to_url": there.get("url") or "",
            "sent": row.get("tx_count") or 0,
            "received": row.get("rx_count") or 0
            if rdma or row.get("flow_tracking_enabled") else None,
            # These came to the receiver, which had no time for them.
            "too_slow": None if rdma else row.get("rx_left_out"),
            "unit": "messages" if rdma else "packets", "frame_size": row.get("frame_size"),
            "same_size": _same_size(config),
            "began_ago": round(max(0.0, now - began), 2),
            "ended_ago": None if runs else round(max(0.0, now - (ended or began)), 2),
            "settings": settings_of(config)})
    return sorted(out, key=lambda t: t["began_ago"])


# ─── the way of the packets ──────────────────────────────────────────────────

class Node:
    """A switch on the way. `name` is that of the list, or what LLDP says of a
    switch that is not in it."""

    def __init__(self, name: str, switch: Optional[Dict[str, Any]] = None):
        self.name, self.switch = name, switch
        self.shown = name       # shorter, for the texts
        self.into: set = set()
        self.out: set = set()


class Map:
    """The switches and who is beside whom."""

    def __init__(self, telemetry, switches: List[Dict[str, Any]], at: float):
        self.nodes = {s["name"]: Node(s["name"], s) for s in switches}
        self.beside: Dict[str, Dict[str, set]] = {}     # {node: {node: its own ports}}
        self.index: Dict[Tuple[str, str], str] = {}
        self.ports: Dict[str, set] = {}
        self.about: Dict[str, str] = {}
        for labels, value in telemetry.query("last_over_time(switch_port_ifindex[10m])", at):
            self.index[labels.get("switch", ""), str(int(value))] = labels.get("port", "")
        for labels, _value in telemetry.query("last_over_time(switch_port_in_packets_total[10m])", at):
            self.ports.setdefault(labels.get("switch", ""), set()).add(labels.get("port", ""))
        for labels, _value in telemetry.query("switch_neighbor_info", at):
            one, other = labels.get("switch", ""), self.find(labels.get("neighbor", ""))
            self.about[other] = labels.get("neighbor_about", "")
            if one in self.nodes and labels.get("port"):
                self.beside.setdefault(one, {}).setdefault(other, set()).add(labels["port"])
                self.beside.setdefault(other, {}).setdefault(one, set())

    def shorten(self) -> None:
        """Without the domain, when that is still one device"""
        short = [key.split(".")[0] for key in self.nodes]
        for key, node in self.nodes.items():
            bare = key.split(".")[0]
            if bare and not key.replace(".", "").isdigit() and short.count(bare) == 1:
                node.shown = bare

    def beyond(self, key: str) -> Dict[str, set]:
        """{a switch that is not measured: the ports of this one to it}. Where
        the way is not known, the packets go through some of them."""
        found = {}
        for other, ports in self.beside.get(key, {}).items():
            ports = {p for p in ports if not _MANAGEMENT.search(p)}
            if ports and not self.nodes[other].switch and is_switch(
                    {"name": other, "about": self.about.get(other)}):
                found[other] = ports
        return found

    def find(self, name: str, addresses: List[str] = ()) -> str:
        """The key of a neighbour, which is added if it is not in the list."""
        for key, node in self.nodes.items():
            if node.switch and node.switch.get("address") in addresses:
                return key
        for key, node in self.nodes.items():
            if _same(key, name) or node.switch and _same(node.switch.get("hostname"), name):
                return key
        self.nodes[name] = Node(name)
        return name

    def beside_server(self, end: Dict[str, Any]) -> Tuple[str, str]:
        """(switch, its port) on the other side of a port of a server"""
        for one in end.get("neighbors") or ():
            if not one.get("sys_name") and not one.get("mgmt_ips"):
                continue
            key = self.find(str(one.get("sys_name") or one["mgmt_ips"][0]),
                            [str(a) for a in one.get("mgmt_ips") or ()])
            said = [str(one.get("port_descr") or ""), str(one.get("port_id") or "")]
            has = self.ports.get(key, set())
            port = next((p for p in said if p in has), "")
            return key, port or self.index.get((key, said[1]), "")
        return "", ""

    def layers(self, first: str, last: str) -> Optional[List[List[str]]]:
        """The switches of all shortest ways, step by step."""
        def far(start):
            found, now = {start: 0}, [start]
            while now:
                nxt = []
                for key in now:
                    for other in self.beside.get(key, ()):
                        if other not in found:
                            found[other] = found[key] + 1
                            nxt.append(other)
                now = nxt
            return found
        there, back = far(first), far(last)
        if last not in there:
            return None
        length = there[last]
        return [sorted(k for k in there if there[k] == at and back.get(k) == length - at)
                for at in range(length + 1)]


# ─── what the counters say ───────────────────────────────────────────────────

class Counters:
    """How much every counter of the ports on the way rose during the test."""

    def __init__(self, telemetry, ports: Dict[str, set], times: Dict[str, Tuple[float, float]]):
        self.rose: Dict[Tuple[str, str, str, str], float] = {}
        self.cleared: set = set()
        self.nothing_before: set = set()        # switches whose values began during the test
        for switch, names in ports.items():
            start, end = times[switch]
            window = f"{max(10, int(end - start) + 1)}s"
            which = (f'{{__name__=~"switch_(port|queue|pfc)_.*_total", switch={_quoted(switch)}, '
                     f"port=~{_any_of(names)}}}")
            first = {self._key(la): v for la, v in telemetry.query(which, start)}
            older = {self._key(la): v for la, v in telemetry.query(
                f"last_over_time({which}[1d])", start)}
            last = {self._key(la): v for la, v in telemetry.query(
                f"last_over_time({which}[{window}])", end)}
            if last and not first:
                self.nothing_before.add(switch)
            for way in ("in", "out"):
                for labels, value in telemetry.query(
                        f"resets(switch_port_{way}_packets_total{{switch={_quoted(switch)}, "
                        f"port=~{_any_of(names)}}}[{window}])", end):
                    if value:
                        self.cleared.add((switch, labels.get("port", "")))
            for key, value in last.items():
                if key in first:
                    self.rose[key] = value - first[key]
                elif first and key[0] in _DROPS:
                    # Some switches send a counter only when it is not zero.
                    self.rose[key] = value - older.get(key, 0)
            self.cleared |= {(k[1], k[2]) for k, v in self.rose.items() if v < 0}
        self.rose = {k: v for k, v in self.rose.items() if (k[1], k[2]) not in self.cleared}

    @staticmethod
    def _key(labels: Dict[str, str]) -> Tuple[str, str, str, str]:
        return (labels.get("__name__", ""), labels.get("switch", ""),
                labels.get("port", ""), labels.get("queue") or labels.get("priority") or "")

    def of(self, name: str, switch: str, ports) -> Optional[float]:
        """The sum over these ports, or None if one of them is not measured."""
        total = 0.0
        for port in ports:
            found = [v for k, v in self.rose.items() if k[:3] == (name, switch, port)]
            if not found:
                return None
            total += sum(found)
        return total if ports else None

    def parts(self, name: str, switch: str, ports) -> List[Tuple[float, str, str]]:
        """[(how many, port, queue)] of those that rose, the most first"""
        return sorted(((v, k[2], k[3]) for k, v in self.rose.items()
                       if k[0] == name and k[1] == switch and k[2] in ports and v > 0),
                      reverse=True)


# ─── the report ──────────────────────────────────────────────────────────────

def _number(value: Any) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) \
        else None


def _checked(body: Dict[str, Any]) -> List[Dict[str, Any]]:
    streams = body.get("streams")
    if not isinstance(streams, list) or not streams or len(streams) > 1000 \
            or not all(isinstance(s, dict) for s in streams):
        raise Wrong("The request names no stream.")
    for one in streams:
        if _number(one.get("sent")) is None or _number(one.get("began_ago")) is None:
            raise Wrong("It is not known when the stream began, or how much it has sent.")
    for end in ("from", "to"):
        if not isinstance(body.get(end), dict):
            raise Wrong("The request doesn't say from where to where the stream goes.")
    return streams


def _seen(telemetry, switch: str, start: float, end: float) -> List[Tuple[float, float]]:
    """[(a time, from when the newest counts are that the database had then)]"""
    rows = telemetry.query_range(f"switch_seen_time_seconds{{switch={_quoted(switch)}}}",
                                 start, end, telemetry.SCRAPE) if end > start else []
    rows = [values for labels, values in rows if labels.get("part") == "counts"] or \
        [values for _labels, values in rows]
    rows = [values for values in rows if values]
    return max(rows, key=lambda v: v[-1][1]) if rows else []


def _from_before(telemetry, switch: str, moment: float, now: float) -> float:
    """When the database had the newest counts from before this moment, and no
    newer ones: packets of the test would be in them."""
    values = _seen(telemetry, switch, moment, min(now, moment + LATEST))
    return next((at for at, newest in reversed(values) if newest <= moment), moment)


def _arrived(telemetry, switch: str, moment: float, now: float) -> Tuple[float, float]:
    """(when what the switch had at this moment was in the database, 0), or
    (now, how many seconds of its values are still to come)."""
    values = _seen(telemetry, switch, moment, min(now, moment + LATEST))
    for at, newest in values:
        if newest >= moment:
            return at, 0.0
    if not values or now > moment + LATEST or values[-1][0] < now - 6 * telemetry.SCRAPE:
        return moment, 0.0      # nothing more comes from it
    return now, max(1.0, moment - values[-1][1])


def report(body: Dict[str, Any], telemetry, now: Optional[float] = None) -> Dict[str, Any]:
    """`body`: {"streams": [{"name", "sent", "received", "too_slow", "began_ago",
    "ended_ago", "unit"}], "from": {"server", "port", "neighbors"}, "to": the
    same, "beside": [names of other streams on these ports]}. The streams have
    the same ends and are counted together: a switch can't tell them apart.
    """
    made = measured(body, telemetry, now)
    return made if isinstance(made, dict) else made.answer()


def measured(body: Dict[str, Any], telemetry, now: Optional[float] = None
             ) -> Union["Report", Dict[str, Any]]:
    """The counts of a test, or an answer that says for how long to wait."""
    streams = _checked(body)
    now = time.time() if now is None else now
    runs = any(_number(s.get("ended_ago")) is None for s in streams)
    began = now - max(s["began_ago"] for s in streams)
    ended = now if runs else now - min(s["ended_ago"] for s in streams)

    switches = telemetry.settings()["switches"]
    way = _way(telemetry, body, switches, ended)
    slowest = max([n.switch.get("every") or 10 for layer in way["layers"] or () for n in layer
                   if n.switch] or [0])
    settled = slowest + telemetry.SCRAPE + AFTER if slowest else 0.0
    if not runs and now < ended + settled:
        return {"state": "waiting", "seconds": int(ended + settled - now) + 1,
                "text": "Waits for the last counts of the switches."}
    # Each switch has times of its own: what it sends can be late.
    times = {}
    for node in [n for layer in way["layers"] or () for n in layer if n.switch]:
        every = node.switch.get("every") or 10
        start = _from_before(telemetry, node.name, began - BEFORE, now)
        end = now
        if not runs:
            last = ended + every + AFTER
            end, wait = _arrived(telemetry, node.name, last, now)
            if wait:
                return {"state": "waiting", "seconds": int(wait) + telemetry.SCRAPE,
                        "text": f"Waits for the last counts of {node.shown}, which sends its "
                                f"values {_span(wait + now - last)} late."}
            end = min(now, max(end, ended + settled))
        times[node.name] = (min(start, end), end)
    return Report(telemetry, body, streams, way, times, began, ended, runs)


def _way(telemetry, body: Dict[str, Any], switches: List[Dict[str, Any]], at: float
         ) -> Dict[str, Any]:
    """{"layers": [[Node]] or None, "why": what is missing}"""
    sender, receiver = body["from"], body["to"]
    if _direct(sender, receiver) or _direct(receiver, sender):
        return {"layers": None, "why": "", "direct": True}
    if not switches:
        return {"layers": None, "why": "No switch is in the Telemetry tab yet."}
    net = Map(telemetry, switches, at)
    first, into = net.beside_server(sender)
    last, out = net.beside_server(receiver)
    net.shorten()
    shown = {key: node.shown for key, node in net.nodes.items()}
    if not first or not last:
        why = " ".join(f"What is on the other side of {end['port']} of {end.get('server')} is not "
                       "known: no LLDP comes in there." if end.get("port") else
                       "The port that receives is not known."
                       for key, end in ((first, sender), (last, receiver)) if not key)
        near = net.nodes[first or last] if first or last else None
        if near is None or not near.switch or not (into or out):
            return {"layers": None, "why": why}
        # One end is known, so at least the switch there can be measured.
        near.into, near.out = {into} - {""}, {out} - {""}
        return {"layers": [[near], []] if first else [[], [near]], "open": True,
                "why": f"{why} So only the way {'into' if first else 'out of'} {near.shown} is "
                       "measured."}
    if not net.nodes[first].switch and not net.nodes[last].switch:
        both = shown[first] if first == last else _and([shown[first], shown[last]])
        return {"layers": None, "why": f"{both} {'is' if first == last else 'are'} not measured. "
                "Add it in the Telemetry tab."}
    keys = net.layers(first, last)
    known = keys is not None
    keys = keys or [[first], [], [last]]
    layers = [[net.nodes[k] for k in keys_here] for keys_here in keys]
    layers[0][0].into = {into} if into else set()
    layers[-1][0].out = {out} if out else set()
    for number, here in enumerate(keys[:-1]):
        for one in here:
            for other in keys[number + 1]:
                net.nodes[one].out |= net.beside.get(one, {}).get(other, set())
                net.nodes[other].into |= net.beside.get(other, {}).get(one, set())
    if known:
        return {"layers": layers, "why": ""}
    beyond = {}
    for key, side in ((first, layers[0][0].out), (last, layers[-1][0].into)):
        for other, ports in net.beyond(key).items() if net.nodes[key].switch else ():
            side |= ports
            beyond[other] = shown[other]
    return {"layers": layers, "beyond": sorted(beyond.values()), "why":
            f"How {shown[first]} and {shown[last]} are connected is not known: a switch between "
            "them is not in the Telemetry tab, or sends no LLDP." + (
                f" So all ports to {_and(sorted(beyond.values()))} are counted together."
                if beyond else "")}


def _direct(end: Dict[str, Any], other: Dict[str, Any]) -> bool:
    """Whether a cable goes from the one port to the other one"""
    return bool(other.get("port")) and any(
        _same(str(one.get("sys_name") or ""), str(other.get("server") or ""))
        and other["port"] in (one.get("port_descr"), one.get("port_id"))
        for one in end.get("neighbors") or ())


class Report:
    def __init__(self, telemetry, body, streams, way, times, began, ended, runs):
        self.telemetry, self.body, self.streams, self.way = telemetry, body, streams, way
        self.times, self.began, self.ended, self.runs = times, began, ended, runs
        self.start = start = min([t[0] for t in times.values()] or [began - BEFORE])
        self.end = end = max([t[1] for t in times.values()] or [ended])
        self.sender = str(body["from"].get("server") or "the sender")
        self.receiver = str(body["to"].get("server") or "the receiver")
        self.unit = str(streams[0].get("unit") or "packets")
        self.sent = sum(s["sent"] for s in streams)
        counts = [_number(s.get("received")) for s in streams]
        self.received = None if None in counts else sum(counts)
        self.too_slow = 0 if self.received is None or runs or self.unit != "packets" else min(
            max(0, self.sent - self.received),
            sum(_number(s.get("too_slow")) or 0 for s in streams))
        self.layers: List[List[Node]] = way["layers"] or []
        self.nodes = [n for layer in self.layers for n in layer]
        self.measured = [n for n in self.nodes if n.switch and (n.into or n.out)]
        self.notes: List[str] = [way["why"]] if way["why"] else []
        self.shown = {n.name: n.shown for n in self.nodes}
        self.counters = Counters(telemetry, {n.name: n.into | n.out for n in self.measured}, times)
        # Protocols of the switches and servers send a few packets on every port.
        self.slack = 50 + 3 * (end - start)

    # what is between two counts: ("in", layer number) or ("before", layer number)
    def steps(self) -> List[Dict[str, Any]]:
        out = [{"name": f"Sent by {self.sender}", "port": self.body["from"].get("port") or "",
                "count": self.sent, "at": -0.5, "unit": self.unit}]
        for number, layer in enumerate(self.layers):
            if not layer:
                continue
            names = _and([n.shown for n in layer])
            for text, ports_of, counter, at in (
                    ("Into", lambda n: n.into, "switch_port_in_packets_total", number),
                    ("Out of", lambda n: n.out, "switch_port_out_packets_total", number + 0.5)):
                counts = [self.counters.of(counter, n.name, ports_of(n)) if n.switch else None
                          for n in layer]
                ports = [p for n in layer for p in sorted(ports_of(n))]
                out.append({"name": f"{text} {names}", "at": at, "unit": "packets",
                            "port": ports[0] if len(ports) == 1 else
                            f"{len(ports)} ports" if ports else "",
                            "count": None if None in counts else sum(counts)})
        if self.way.get("open"):
            out = [s for s in out if s["port"] or s["at"] < 0]
        if not self.body["to"].get("port"):
            return out
        end = {"port": self.body["to"].get("port") or "", "unit": self.unit}
        if self.too_slow:
            out.append({**end, "name": f"Into {self.receiver}", "at": len(self.layers) + 0.0,
                        "count": self.received + self.too_slow})
        out.append({**end, "name": f"Received by {self.receiver}", "count": self.received,
                    "at": len(self.layers) + 0.5 * bool(self.too_slow)})
        return out

    def dropped(self, node: Node) -> List[Tuple[float, str, str]]:
        """[(packets, port, queue)] that the switch dropped on the way out, or
        else on the way in. The counter of the port has those of its queues too."""
        found = []
        for port in node.out:
            queues = self.counters.parts(_DROPS[0], node.name, {port})
            whole = self.counters.parts(_DROPS[1], node.name, {port})
            found += queues or whole
        return sorted(found or self.counters.parts(_DROPS[2], node.name, node.into), reverse=True)

    def has_drops(self, node: Node) -> bool:
        return any(k[0] in _DROPS and k[1] == node.name for k in self.counters.rose)

    def damaged(self, node: Node, ports) -> float:
        return sum(max((sum(v for v, _p, _q in self.counters.parts(name, node.name, {port}))
                        for name in ("switch_port_in_errors_total",
                                     "switch_port_in_fcs_errors_total")), default=0)
                   for port in ports)

    def beside(self, number: int) -> str:
        """What is behind the layer with this number"""
        if number < 0:
            return self.sender
        if number >= len(self.layers) or not self.layers[number]:
            return self.receiver if number >= len(self.layers) else \
                _and(self.way.get("beyond") or ["the next switch"])
        return _and([n.shown for n in self.layers[number]])

    def queue_words(self, node: Node, number: int) -> str:
        port, queue = self.dropped(node)[0][1:]
        if port in node.out:
            return (f"Queue {queue} of its port to {self.beside(number + 1)} was full." if queue
                    else f"Its port {port} to {self.beside(number + 1)} was full.")
        return f"It dropped them on port {port}, where they came in."

    def places(self, steps: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """[{"count", "where", "why", "after": the number of the step}] of the
        losses, the most first."""
        found = []
        good, least = [], None
        for number, step in enumerate(steps):
            step["other"] = False
            if step["count"] is None or step["unit"] != "packets":
                continue
            # What has arrived was in every switch on the way.
            if self.received is not None and step["count"] < self.received - self.slack:
                step["short"] = True
                continue
            if least is not None and step["count"] > least + self.slack:
                step["other"] = True        # other traffic is in it, so it says nothing
                continue
            least = step["count"] if least is None else min(least, step["count"])
            good.append(number)
        for before, after in zip(good, good[1:]):
            gap = steps[before]["count"] - steps[after]["count"]
            if steps[before]["at"] >= len(self.layers):
                found.append({"count": self.too_slow, "where": f"in {self.receiver}", "sure": True,
                              "why": "They came in there, and its receiver was too slow for this "
                                     "rate.", "after": after})
                continue
            inside = [(n, node) for n, layer in enumerate(self.layers) for node in layer
                      if steps[before]["at"] <= n and n + 0.5 <= steps[after]["at"]]
            known = [(sum(d[0] for d in self.dropped(node)), n, node) for n, node in inside]
            known = [k for k in known if k[0] > 0]
            if gap <= self.slack and not known:
                continue
            found += self._split(steps[before], steps[after], after, max(0.0, gap), inside, known)
        return sorted(found, key=lambda p: -p["count"])

    def _split(self, before, after, step, gap, inside, known) -> List[Dict[str, Any]]:
        dropped = sum(k[0] for k in known)
        if len(inside) == 1 and before["at"] == inside[0][0] \
                and after["at"] == inside[0][0] + 0.5:
            # Between the way in and the way out of one switch
            number, node = inside[0]
            count = gap if gap > self.slack else min(dropped, self.missing())
            if not count:
                return []
            why = self.queue_words(node, number) if known else \
                "None of its drop counters for these ports rose." if self.has_drops(node) else \
                "Its drop counters are not measured."
            return [{"count": count, "where": f"in {node.shown}", "why": why, "after": step,
                     "sure": True}]
        out = []
        rest = gap
        for count, number, node in sorted(known, key=lambda k: -k[0]):
            count = min(count, rest if gap > self.slack else self.missing())
            if count > 0:
                rest -= count
                out.append({"count": count, "where": f"in {node.shown}", "after": step,
                            "why": self.queue_words(node, number), "sure": True})
        if rest > self.slack:
            one, other = self.beside(int(before["at"] // 1)), self.beside(int(-(-after["at"] // 1)))
            hidden = [n.shown for n in dict.fromkeys(node for _n, node in inside) if not n.switch]
            open_way = any(not layer and before["at"] <= n and n + 0.5 <= after["at"]
                           for n, layer in enumerate(self.layers))
            node = next((n for n in self.nodes if n.switch and
                         n in (self.layers[int(after["at"])] if after["at"] < len(self.layers)
                               else [])), None)
            bad = self.damaged(node, node.into) if node else 0
            why = (f"{node.shown} counted {_n(bad)} damaged packets there: look at the cable and "
                   "the optics." if bad else
                   f"{_and(hidden)} {'is' if len(hidden) == 1 else 'are'} not measured." if hidden
                   else "The way between them is not known." if open_way else
                   f"{one} sent them, and {other} did not count them. It may be too slow "
                   "for this rate." if other == self.receiver and not self.too_slow else
                   f"{one} sent them, and they did not come in there.")
            out.append({"count": rest, "where": f"between {one} and {other}", "why": why,
                        "after": step, "sure": not hidden and not open_way})
        return out

    def missing(self) -> float:
        """Packets that were sent and not received, or that are known to be lost"""
        if self.unit != "packets":
            return 0.0
        return max(0.0, self.sent - self.received) if self.received is not None else 1e18

    # the facts below the verdict
    def when(self) -> str:
        """When the drops were, counted from the start of the test"""
        first, last = None, None
        step = max([n.switch.get("every") or 10 for n in self.measured] + [self.telemetry.SCRAPE,
                   (self.end - self.start) / 2000])
        late = max([n.switch.get("every") or 10 for n in self.measured] or [0]) / 2
        for node in self.measured:
            ports = {p for _v, p, _q in self.dropped(node)}
            if not ports:
                continue
            which = (f"{{switch={_quoted(node.name)}, port=~{_any_of(ports)}, "
                     f'__name__=~"{"|".join(_DROPS)}"}}')
            for _labels, values in self.telemetry.query_range(which, self.start, self.end, step):
                shift = self.times[node.name][0] - (self.began - BEFORE)    # how late they come
                values = [(at - shift, value) for at, value in values]
                for (before, a), (at, b) in zip(values, values[1:]):
                    if b > a:
                        first = min(before, first) if first else before
                        last = max(at, last or 0)
        if first is None:
            return ""
        whole = self.ended - self.began
        one, other = max(0.0, first - self.began - late), min(whole, last - self.began - late)
        if one <= step + late and other >= whole - step - late:
            return "all the time" if not self.runs else "from the start until now"
        if other - one <= step:
            return f"at about {_span(one)}"
        return f"from about {_span(one)} to {_span(other)}"

    def facts(self) -> List[Dict[str, str]]:
        out = []

        def add(name, text, level=""):
            out.append({"name": name, "text": text, "level": level})
        if self.received is not None and self.sent and not self.runs:
            lost = max(0.0, self.sent - self.received)
            share = 100 * lost / self.sent
            add("Lost", f"{_n(lost)} of {_n(self.sent)} {self.unit}" + (
                f" ({share:.2f}%)" if share >= 0.01 else " (less than 0.01%)" if lost else ""))
        when = self.when()
        if when:
            add("Drops", when, "warn")
        if not self.measured:
            return out
        add("Pause frames (PFC)", *self._pause())
        marked = [(self.counters.parts("switch_queue_ecn_marked_packets_total", n.name, n.out), n)
                  for n in self.measured]
        marked = [(sum(v for v, _p, _q in parts), n) for parts, n in marked if parts]
        if marked:
            add("Marked for congestion (ECN)", "; ".join(
                f"{_n(v)} packets by {n.shown}" for v, n in marked), "warn")
        add("Errors on the links", *self._errors())
        add("Links and neighbours", *self._sessions())
        return out

    def _measures(self, *names: str) -> bool:
        return any(k[0] in names for k in self.counters.rose)

    def _pause(self) -> Tuple[str, str]:
        found = []
        for node in self.measured:
            for way, verb, ports in (("out", "sent", node.into | node.out),
                                     ("in", "got", node.into | node.out)):
                parts = self.counters.parts(f"switch_pfc_{way}_frames_total", node.name, ports) \
                    or self.counters.parts(f"switch_port_{way}_pause_frames_total", node.name, ports)
                if parts:
                    found.append(f"{node.shown} {verb} {_n(sum(v for v, _p, _q in parts))}, most on "
                                 f"port {parts[0][1]}"
                                 + (f" with priority {parts[0][2]}" if parts[0][2] else ""))
        if found:
            return "; ".join(found), "warn"
        there = self._measures(*(f"switch_{a}_{w}_{b}_total" for w in ("in", "out")
                                 for a, b in (("pfc", "frames"), ("port", "pause_frames"))))
        return ("none" if there else "not measured"), ""

    def _errors(self) -> Tuple[str, str]:
        found = [f"{_n(self.damaged(n, {p}))} on port {p} of {n.shown}" for n in self.measured
                 for p in sorted(n.into | n.out) if self.damaged(n, {p})]
        if found:
            return "; ".join(found), "bad"
        return ("none" if self._measures("switch_port_in_errors_total",
                                         "switch_port_in_fcs_errors_total")
                else "not measured"), ""

    def _sessions(self) -> Tuple[str, str]:
        window = f"{max(10, int(self.end - self.start) + 1)}s"
        names = _any_of(n.name for n in self.measured)
        down, up = [], set()
        for labels, value in self.telemetry.query(
                f"min_over_time(switch_session_up{{switch=~{names}}}[{window}])", self.end):
            what = labels.get("protocol", "")
            before = self.telemetry.query(
                "switch_session_up{" + ", ".join(f"{k}={_quoted(v)}" for k, v in labels.items()
                                                 if k != "__name__") + "}", self.start) \
                if not value else ()
            if value:
                up.add(what)
            elif before and before[0][1]:       # one that was down before is no news
                down.append(f"{what} to {labels.get('neighbor')} on "
                            f"{self.shown.get(labels.get('switch'), labels.get('switch'))} was down")
        for node in self.measured:
            for labels, value in self.telemetry.query(
                    f"min_over_time(switch_port_up{{switch={_quoted(node.name)}, "
                    f"port=~{_any_of(node.into | node.out)}}}[{window}])", self.end):
                if not value:
                    down.append(f"port {labels.get('port')} of {node.shown} was down")
        if down:
            return "; ".join(down), "bad"
        return (f"the links and {_and(sorted(up))} stayed up" if up else "the links stayed up"), ""

    def verdict(self, places: List[Dict[str, Any]]) -> Tuple[str, str]:
        """(text, "ok", "warn" or "bad")"""
        if self.runs:
            dropped = sorted(((sum(d[0] for d in self.dropped(n)), at, n)
                              for at, layer in enumerate(self.layers) for n in layer if n.switch
                              if self.dropped(n)), key=lambda d: -d[0])
            if not dropped:
                return ("The test still runs. No switch on the way has dropped a packet so far."
                        if any(self.has_drops(n) for n in self.measured)
                        and not self.way.get("open") else "The test still runs."), "ok"
            count, at, node = dropped[0]
            return (f"The test still runs. So far {node.shown} has dropped {_n(count)} packets. "
                    f"{self.queue_words(node, at)}"), "bad"
        if self.received is None:
            found = [p for p in places if p["count"] > 0]
            if not found:
                port = self.body["to"].get("port")
                return ((f"{self.receiver} did not count what came in" if port else
                         "The stream has no port that receives") + ", so the loss is not known."
                        + (self._came_in() if self.way.get("open") else
                           " The switches lost nothing." if self.measured else "")), "warn"
            total = sum(p["count"] for p in found)
        else:
            total = self.sent - self.received
            found = places
        if total <= 0:
            resent = [n for n in self.measured if self.dropped(n)]
            text = f"No {self.unit[:-1]} was lost."
            if resent and self.unit != "packets":
                count = sum(d[0] for n in resent for d in self.dropped(n))
                return (f"{text} But {_and([n.shown for n in resent])} dropped {_n(count)} packets, "
                        "which the sender had to send again."), "warn"
            return text, "ok"
        text = f"{_n(total)} {self.unit} lost"
        if not found or self.unit != "packets":
            if self.unit != "packets" and any(self.dropped(n) for n in self.measured):
                return f"{text}. The switches dropped packets, see below.", "bad"
            if self.way.get("direct"):
                return (f"{text}. The two ports are connected directly, so they were lost on the "
                        f"cable or in {self.receiver}, which may be too slow for this rate."), "bad"
            return (f"{text}. Where is not known." if not self.measured else
                    f"{text}. The counts of the switches don't show where."), "bad"
        rest = total - sum(p["count"] for p in found)
        if len(found) == 1 and abs(rest) <= max(self.slack, total * 0.01):
            return f"{text}, all of them {found[0]['where']}. {found[0]['why']}".strip(), "bad"
        text += ". " + " ".join(f"{_n(p['count'])} {p['where']}: {p['why']}" for p in found[:4])
        if rest > self.slack:
            text += f" Where the other {_n(rest)} were lost is not known."
        return text, "bad"

    def _came_in(self) -> str:
        """For a test of which only the first switch is known"""
        first = next(iter(self.layers[0]), None)
        count = self.counters.of("switch_port_in_packets_total", first.name, first.into) \
            if first else None
        return "" if count is None or count < self.sent - self.slack or self.unit != "packets" \
            else f" All packets came into {first.shown}."

    def answer(self) -> Dict[str, Any]:
        steps = self.steps()
        places = self.places(steps) if (self.layers or self.too_slow) and not self.runs else []
        text, level = self.verdict(places)
        for place in places:
            step = steps[place["after"]]
            words = place["why"].split(". ")[0].rstrip(".")
            queue = re.match(r"Queue (.+?) of its port", words)
            step["fewer"] = step.get("fewer", 0) + place["count"]
            step["why"] = f"dropped in queue {queue[1]}" if queue else f"lost {place['where']}"
        self._notes(steps)
        for step in steps:
            for key in ("count", "fewer"):
                if step.get(key) is not None:
                    step[key] = int(round(step[key]))
        names = [str(s.get("name") or "?") for s in self.streams]
        return {
            "state": "ready", "runs": self.runs, "verdict": text, "level": level,
            "streams": names, "seconds": round(self.ended - self.began, 1),
            "ended": self.ended,
            "steps": [{k: s.get(k) for k in ("name", "port", "count", "unit", "fewer", "why",
                                             "other", "short")} for s in steps],
            "facts": self.facts(), "notes": self.notes,
        }

    def _notes(self, steps: List[Dict[str, Any]]) -> None:
        add = self.notes.append
        if self.way.get("direct"):
            add("The two ports are connected directly: no switch is between them.")
        if self.runs:
            add("The counts are from different moments while the test runs, so they can't be "
                "compared yet.")
        if len(self.streams) > 1:
            add(f"These {len(self.streams)} streams go the same way at the same time, and a "
                "switch can't tell them apart. They are counted together.")
        beside = [str(name) for name in self.body.get("beside") or ()]
        if beside:
            add(f"Other streams used the same ports: {', '.join(beside[:8])}"
                f"{' and more' if len(beside) > 8 else ''}. The switches count them too.")
        hidden = sorted({n.shown for n in self.nodes if not n.switch}
                        | set(self.way.get("beyond") or ()))
        if hidden:
            add(f"Not measured, because not in the Telemetry tab: {_and(hidden)}.")
        for node in self.nodes:
            if node.switch and not any(k[1] == node.name for k in self.counters.rose) \
                    and not any(c[0] == node.name for c in self.counters.cleared):
                add(f"No values of {node.shown} from before the test are stored, so it can't be "
                    "compared." if node.name in self.counters.nothing_before else
                    f"No values of {node.shown} are stored for this time."
                    if node.into or node.out else
                    f"Which ports of {node.shown} the packets used is not known.")
        for switch, port in sorted(self.counters.cleared):
            add(f"The counters of port {port} of {self.shown.get(switch, switch)} were cleared during the test, so they "
                "are left out.")
        crossed = [s["name"][0].lower() + s["name"][1:] for s in steps if s.get("other")]
        if crossed:
            add(f"Other traffic is in the count {_and(crossed)}, so that count says nothing "
                "about this stream.")
        short = [s["name"][0].lower() + s["name"][1:] for s in steps if s.get("short")]
        if short:
            add(f"More packets have arrived than were counted {_and(short)}, so that count is not "
                "complete and was left out.")
        shared = any(n.switch and self.dropped(n) for n in self.measured)
        if shared:
            add("A queue counts the packets of all traffic that goes through it.")
        if self.unit != "packets" and self.measured:
            add(f"netgen counts {self.unit} here and the switches count packets, so the two "
                "can't be compared.")
