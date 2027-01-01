"""What the client knows of telemetry: which server collects, which switches
are there or were found, and what a test report needs. No windows in here:
those are in widgets/telemetry_*.py."""
from __future__ import annotations

import html
import re
import time
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Tuple
from urllib.parse import quote, urlsplit

import requests

from utils.server_errors import body_reason, request_error_reason
from utils.telemetry_gnmi import KINDS

# How a kind of data is called in the table
SHORT = {"ports": "ports", "drops": "drops", "queues": "queues",
         "sessions": "BGP, OSPF, IS-IS", "optics": "optics", "system": "CPU, memory"}
SERVER_DATA = "Streams, loss, ports, devices"
DESTINATION_DATA = "Telemetry server, gets all values"
COLLECTOR_DATA = "Telemetry server, stores all values"
FOUND_TEXT = "Select it and press Add Switch…"
OLDER = "runs an older netgen without telemetry"
# A computer sends LLDP as well. SONiC and others name their Linux too.
_COMPUTER = re.compile(r"\b(ubuntu|debian|red ?hat|rhel|rocky|alma|centos|fedora|suse|esxi|vmware|"
                       r"windows|proxmox|raspbian|netgen)\b", re.I)
_SWITCH = re.compile(r"sonic|cumulus|dent\b|switch|arista|onos|openswitch", re.I)


class Answer(NamedTuple):
    data: Any           # what the server sent, None without a usable answer
    error: str          # why not, "" when all is good
    code: int           # of HTTP, 0 when there was no answer

    @property
    def older(self) -> bool:
        """This server has no telemetry: its netgen is too old. From 0.5.435
        on it says so with Flask's own words in JSON."""
        return self.code == 404 and (not isinstance(self.data, dict) or
                                     "URL was not found" in str(self.data.get("error")))


def ask(server: str, path: str, body: Any = None, method: str = "",
        seconds: float = 8, **more) -> Answer:
    """One request to a netgen server. Not in the window's thread. The login
    is added by utils.server_login. Never raises."""
    try:
        said = requests.request(
            method or ("GET" if body is None else "POST"), server.rstrip("/") + path,
            timeout=(min(seconds, 5), seconds),
            **({} if body is None else {"json": body}), **more)
    except requests.RequestException as exc:
        return Answer(None, request_error_reason(exc), 0)
    try:
        data = said.json()
    except ValueError:
        data = None
    if said.status_code >= 400:
        return Answer(data, body_reason(data, said.status_code), said.status_code)
    if not isinstance(data, dict):
        return Answer(None, "the answer can't be read", said.status_code)
    return Answer(data, "", said.status_code)


def sentence(reason: str) -> str:
    """A reason as a sentence of its own"""
    reason = reason.strip()
    return reason[:1].upper() + reason[1:] + ("" if reason.endswith((".", "…", "?", "!")) else ".")


def host_of(address: str) -> str:
    return urlsplit(address if "://" in address else f"//{address}").hostname or address


# ─── the servers ─────────────────────────────────────────────────────────────

def look(server: str) -> Dict[str, Any]:
    """What a server says of its telemetry and of its neighbours."""
    status = ask(server, "/api/telemetry/status", seconds=15)
    beside = ask(server, "/api/telemetry/neighbors") if status.code == 200 else Answer(None, "", 0)
    return {"status": status.data if status.code == 200 else None,
            "older": status.older, "error": "" if status.older else status.error,
            "code": status.code, "at": time.monotonic(),
            "own_name": (status.data or {}).get("server") or "" if status.code == 200 else "",
            "ports": (beside.data or {}).get("ports") or {}}


def collectors(looks: Dict[str, Dict[str, Any]]) -> List[str]:
    """The servers where telemetry is installed, the one with the most
    switches first."""
    have = [s for s, look_ in looks.items() if (look_["status"] or {}).get("installed")]
    return sorted(have, key=lambda s: -len(looks[s]["status"].get("switches") or ()))


def newer_programs(status: Optional[Dict[str, Any]]) -> str:
    """Which programs of telemetry are older than those that the netgen of
    this server brings: "Telegraf 1.41.0 (1.40.0 is installed)", or ""."""
    status = status or {}
    here = {"telegraf": status.get("collector"), "prometheus": status.get("database")}
    return " and ".join(
        f"{program.capitalize()} {version} ({(here.get(program) or {}).get('version')} is installed)"
        for program, version in (status.get("newer") or {}).items())


def query_address(server: str, status: Dict[str, Any]) -> str:
    host = host_of(server)
    return f"http://{f'[{host}]' if ':' in host else host}:{status.get('port') or 9090}"


# ─── the table ───────────────────────────────────────────────────────────────

def _bare(name: Any) -> str:
    return str(name or "").strip().split(".")[0].lower()


def is_switch(neighbor: Dict[str, Any]) -> bool:
    about = str(neighbor.get("sys_descr") or neighbor.get("about") or "")
    return bool(neighbor.get("sys_name") or neighbor.get("name")) and (
        not _COMPUTER.search(about) or bool(_SWITCH.search(about)))


def data_text(switch: Dict[str, Any]) -> str:
    """What it sends, once that is known; before, what it is asked for"""
    comes = switch.get("comes")
    words = [", ".join(switch.get("protocols") or [SHORT[k]]) if k == "sessions" and comes else
             SHORT.get(k, k) for k in switch.get("data") or () if not comes or k in comes]
    own = len(switch.get("own_paths") or ())
    if own:
        words.append("own path" if own == 1 else f"{own} own paths")
    text = ", ".join(words)
    return text[:1].upper() + text[1:]


def progress_text(said: Dict[str, Any]) -> str:
    """Which data a switch has sent so far, while it is tested"""
    came, refused = said.get("came") or [], said.get("refused") or []
    waits = [k for k in said.get("wanted") or [] if k not in came and k not in refused]
    return " · ".join(f"{what} {', '.join(SHORT.get(k, k) for k in kinds)}" for what, kinds in (
        ("Here:", came), ("Refused:", refused), ("Still to come:", waits)) if kinds)


def ago_text(seconds: Optional[float]) -> str:
    if seconds is None:
        return "never"
    seconds = int(seconds)
    if seconds < 120:
        return f"{seconds} s ago"
    if seconds < 7200:
        return f"{seconds // 60} min ago"
    return f"{seconds // 3600} h ago" if seconds < 172800 else f"{seconds // 86400} days ago"


def _last(one: Dict[str, Any], old: float) -> str:
    """When its last value came or went. `old`: seconds since the server said so"""
    if one.get("ago") is None:
        # What was before is not known of one that does not run.
        return "" if one.get("state") in ("off", "waiting") else ago_text(None)
    return ago_text(one["ago"] + old)


class Row(NamedTuple):
    key: str            # stays the same from one look to the next
    # "collector" (stores the numbers), "switch", "server" (another netgen
    # one), "destination" (gets the numbers too), "found", "found_server"
    kind: str
    label: str
    level: str          # "good", "bad", "wait", "off", "found"
    name: str
    address: str
    beside: str
    data: str
    every: str
    last: str
    text: str           # why it is so
    about: Dict[str, Any]

    @property
    def started(self) -> bool:
        return bool(self.about.get("started"))

    @property
    def hidden(self) -> bool:
        """The user took it out of the list. It is shown on request only."""
        return bool(self.about.get("hidden"))


def _level(state: str) -> str:
    return {"receiving": "good", "sending": "good", "off": "off", "waiting": "off",
            "connecting": "wait", "behind": "wait"}.get(state, "bad")


def _beside_servers(looks, names) -> Dict[str, List[Tuple[str, str, Dict[str, Any]]]]:
    """{switch: [(server, its port, what LLDP says)]}. A switch is known by its
    name; one that sends none, by its address."""
    found: Dict[str, List[Tuple[str, str, Dict[str, Any]]]] = {}
    for server, seen in looks.items():
        for port, some in seen["ports"].items():
            for one in some:
                key = _bare(one.get("sys_name")) or next(iter(one.get("mgmt_ips") or ()), "")
                if key:
                    found.setdefault(key, []).append((names.get(server, server), port, one))
    return found


def _is_it(switch: Dict[str, Any], key: str, neighbor: Dict[str, Any],
           kept: Optional[Dict[str, Dict[str, Any]]] = None) -> bool:
    """Whether this neighbour is the switch of the list. `kept`: it was added
    as the user had corrected it."""
    changed = (kept or {}).get(key) or {}
    if changed.get("name") and _bare(changed["name"]) == _bare(switch.get("name")) \
            or changed.get("address") and changed["address"] == switch.get("address"):
        return True
    return key in {_bare(switch.get("name")), _bare(switch.get("hostname")),
                   _bare(switch.get("address"))} \
        or switch.get("address") in (neighbor.get("mgmt_ips") or [neighbor.get("address")])


def rows_of(collector: str, looks: Dict[str, Dict[str, Any]], names: Dict[str, str]) -> List[Row]:
    """The table of the Telemetry tab. `names`: {server: "TG 0"}."""
    seen_there = looks.get(collector) or {}
    status = seen_there.get("status") or {}
    switches = status.get("switches") or []
    old = time.monotonic() - seen_there.get("at", time.monotonic())
    kept = status.get("found") or {}
    beside = _beside_servers(looks, names)
    rows, used = [], set()
    if status.get("installed"):
        rows.append(_collector_row(collector, names, status))
    for switch in switches:
        places, keys = [], set()
        for key, seen in beside.items():
            if any(_is_it(switch, key, one, kept) for _server, _port, one in seen):
                used.add(key)
                keys.add(key)
                places += [f"{server}, {port}" for server, port, _one in seen]
        if not places:      # it is behind other switches
            places = sorted({s["name"] for s in switches if s is not switch and any(
                _is_it(switch, _bare(n.get("name")), n) for n in s.get("beside") or ())} | {
                s["name"] for n in switch.get("beside") or () for s in switches
                if s is not switch and _is_it(s, _bare(n.get("name")), n)})
        # By these it would be found again when it is removed.
        keys |= {key for s in switches for n in s.get("beside") or () if s is not switch
                 for key in [_bare(n.get("name"))] if key and _is_it(switch, key, n, kept)}
        every = switch.get("every") or 0
        rows.append(Row(
            f"switch {switch['id']}", "switch", switch.get("label") or "",
            "wait" if switch.get("late") else _level(switch.get("state") or ""), switch["name"],
            switch["address"],
            " · ".join(places), data_text(switch), f"{every} s" if every else "",
            _last(switch, old),
            switch.get("text") or "", {**switch, "keys": sorted(keys)}))
    rows += _server_rows(collector, looks, names, status, kept)
    rows += [Row(
        f"destination {one['id']}", "destination", one.get("label") or "",
        _level(one.get("state") or ""), one["name"], urlsplit(one["address"]).netloc, "",
        DESTINATION_DATA, "", _last(one, old),
        one.get("text") or "", one) for one in status.get("destinations") or ()]
    if seen_there.get("error"):     # all of this is from before
        rows = [r if r.kind == "found_server" or r.hidden else
                r._replace(label="Not known", level="off", text="") for r in rows]
    own = {_bare(s["own_name"]) for s in looks.values() if s["own_name"]}
    own |= {_bare(host_of(s)) for s in looks}
    for key, seen in beside.items():
        one = seen[0][2]
        if key in used or key in own or not is_switch(one):
            continue
        used.add(key)
        address = next(iter(one.get("mgmt_ips") or ()), "")
        rows.append(_found(key, one.get("sys_name") or address, address, one, " · ".join(
            f"{server}, {port}" for server, port, _one in seen), kept))
    for switch in switches:     # what is behind them
        for one in switch.get("beside") or ():
            key = _bare(one.get("name"))
            if not key or key in used | own or not is_switch(one) \
                    or any(_is_it(s, key, one, kept) for s in switches):
                continue
            used.add(key)
            by = [s["name"] for s in switches
                  if any(_bare(n.get("name")) == key for n in s.get("beside") or ())]
            rows.append(_found(key, one["name"], one.get("address") or "", one, " · ".join(by), kept))
    return rows


def _collector_row(server: str, names: Dict[str, str], status: Dict[str, Any]) -> Row:
    state = status.get("state")
    label, level = {"ready": ("Running", "good"), "stopped": ("Stopped", "off")}.get(
        str(state), ("Does not run", "bad"))
    title = " · ".join(filter(None, (names.get(server, server), status.get("server") or host_of(server))))
    return Row("collector", "collector", label, level, title,
               query_address(server, status).split("://")[-1], "", COLLECTOR_DATA, "", "",
               (status.get("text") or "") if level == "bad" else
               "Nothing is read or stored. Select it and press Start." if level == "off" else
               "" if any(s.get("started") for s in status.get("switches") or ()) else
               "No switch is started. Select those that you want and press Start."
               if status.get("switches") else
               "It has no switch to read yet. Press Add Switch… and give its address and login.",
               {"started": state != "stopped", "key": OWN_ROW,
                "hidden": bool((status.get("found") or {}).get(OWN_ROW))})


OWN_ROW = "collector"       # the telemetry server among what was taken out of the list


def _found(key: str, name: str, address: str, said: Dict[str, Any], beside: str,
           kept: Dict[str, Dict[str, Any]]) -> Row:
    changed = kept.get(key) or {}
    now = {"name": changed.get("name") or name, "address": changed.get("address") or address}
    return _removed_or(Row(f"found {key}", "found", "Found", "found", now["name"], now["address"],
                           beside, FOUND_TEXT, "", "", "", {
        **now, "port": said.get("gnmi_port") or 0, "key": key,
        "about": said.get("sys_descr") or said.get("about") or "",
        "as_found": {"name": name, "address": address}, "hidden": bool(changed.get("hidden"))}))


def _removed_or(row: Row) -> Row:
    return row._replace(label="Removed", level="off",
                        data="Not in the list. Select it and press Bring Back.") if row.hidden else row


def _server_rows(collector, looks, names, status, kept) -> List[Row]:
    """The other netgen servers, whose numbers the collector can store too"""
    rows, read = [], {}
    for one in status.get("servers") or ():
        read[one["address"].rstrip("/")] = one
    rest = dict(read)
    for server, seen in looks.items():
        if server == collector or not seen["status"]:
            continue
        one = next((rest.pop(a) for a in list(rest) if a == server.rstrip("/")
                    or _bare(rest[a]["name"]) == _bare(seen["own_name"])), None)
        title = f"{names.get(server, server)} · {seen['own_name'] or host_of(server)}"
        about = {"server": server, "own_name": seen["own_name"], "address": (one or {}).get("address"),
                 "started": (one or {}).get("started")}
        key = f"netgen {_bare(seen['own_name']) or host_of(server)}"
        about["keys"] = [key]
        rows.append(_read(title, one, about) if one else _removed_or(Row(
            f"server {server}", "found_server", "Found", "found", title, host_of(server), "",
            "A netgen server. Select it and press Add.", "", "", "",
            {**about, "key": key, "hidden": bool((kept.get(key) or {}).get("hidden"))})))
    rows += [_read(one["name"], one, {"server": "", "own_name": one["name"], "address": address,
                                      "started": one.get("started")})
             for address, one in rest.items()]
    if status.get("state") == "stopped":
        rows = [r._replace(label="Waiting", level="off", text="The telemetry server is stopped.")
                if r.started else r for r in rows]
    return rows


def _read(title, one, about) -> Row:
    label, level, text = \
        ("Stopped", "off", "Nothing is read from it.") if not one.get("started") else \
        ("Receiving", "good", "") if one.get("up") else \
        ("Not reachable", "bad", f"The collector gets no answer from {one['address']}.")
    return Row(f"server {about['server'] or one['address']}", "server", label, level, title,
               one["address"].split("://")[-1], "", SERVER_DATA, "5 s", "", text, about)


def summary(rows: Iterable[Row]) -> Tuple[str, str]:
    """(text, "good", "bad" or "off") for the count above the table"""
    rows = [r for r in rows if not r.hidden]
    wanted = [r for r in rows if r.kind == "switch" and r.level != "off"]
    good = sum(r.level == "good" for r in wanted)
    more = sum(r.kind == "found" for r in rows)
    text = f"{good} of {len(wanted)} receiving" if wanted else \
        "no switch started" if any(r.kind == "switch" for r in rows) else "no switch yet"
    if more:
        text += f", {more} more found" if any(r.kind == "switch" for r in rows) \
            else f", {more} found"
    away = sum(r.kind == "destination" and r.level == "bad" for r in rows)
    if away:
        text += f", {away} not sending"
    down = any(r.kind == "collector" and r.level == "bad" for r in rows)
    return text, "bad" if good < len(wanted) or away or down else "good" if good else "off"


def why_line(rows: List[Row], chosen: List[str]) -> Tuple[str, bool]:
    """(the reason below the table, whether it is a fault): that of the
    selected row, else of the first one with a fault, else that nothing runs."""
    picked = [r for r in rows if r.key in chosen and r.text]
    for row in picked or [r for r in rows if r.level == "bad" and r.text] or \
            [r for r in rows if r.kind == "collector" and r.text]:
        text = f"{row.name}: {row.text}"
        if row.kind in ("switch", "destination") and \
                row.about.get("state") in ("login_refused", "not_allowed"):
            text += " Select it and press Edit… to change them."
        elif row.label == "Stopped" and row.kind != "collector":
            text += " Press Start."
        return text, row.level == "bad"
    return "", False


# ─── the other netgen servers ────────────────────────────────────────────────

def read_servers(collector: str, add: Iterable[str] = (), leave_out: Iterable[str] = (),
                 started: Optional[Dict[str, bool]] = None) -> str:
    """Add these netgen servers to those whose numbers the collector can
    store, or leave some out, or start and stop them: {address: True}. An added
    one is not started. Returns a sentence why that failed, or ""."""
    now = ask(collector, "/api/telemetry/status", seconds=15)
    if now.error:
        return sentence(now.error)
    leave_out = {a.rstrip("/") for a in leave_out if a}
    servers = [{"name": s["name"], "address": s["address"],
                "started": (started or {}).get(s["address"].rstrip("/"), bool(s.get("started")))}
               for s in now.data.get("servers") or () if s["address"].rstrip("/") not in leave_out]
    for server in add:
        said = ask(server, "/api/telemetry/metrics_token")
        if said.error:
            return f"{host_of(server)} {OLDER}." if said.older else \
                f"{host_of(server)}: {sentence(said.error)}"
        servers = [s for s in servers if _bare(s["name"]) != _bare(said.data.get("server"))]
        # This computer can know it by a name or an address that means nothing
        # to the collector: that one takes the first that works.
        at = said.data.get("at")
        servers.append({"name": said.data.get("server") or host_of(server),
                        "address": server.rstrip("/"), "token": said.data.get("token") or "",
                        "addresses": [f"{urlsplit(server).scheme}://{at}"] if at else []})
    why = ask(collector, "/api/telemetry/servers", {"servers": servers}, "PUT", 30).error
    return sentence(why) if why else ""


def read_directly(servers: Dict[str, str]) -> Tuple[List[Tuple[str, str, str]], str]:
    """([(name, address, token)], why not) for a client of the user that reads
    the netgen servers themselves. `servers`: {address: "TG 0"}"""
    found = []
    for server, title in servers.items():
        said = ask(server, "/api/telemetry/metrics_token")
        if said.error:
            return [], f"{title} {OLDER}." if said.older else f"{title}: {sentence(said.error)}"
        found.append((said.data.get("server") or host_of(server), server,
                      said.data.get("token") or ""))
    return found, ""


# ─── latest values ───────────────────────────────────────────────────────────

_UNITS = (("_bits_per_second", "bit/s"), ("_bytes_total", "bytes"), ("_packets_total", "packets"), ("_frames_total", "frames"),
          ("_errors_total", "errors"), ("_discards_total", "packets"), ("_dbm", "dBm"),
          ("_celsius", "°C"), ("_percent", "%"), ("_volts", "V"), ("_ma", "mA"), ("_bytes", "bytes"))
_WORDS = {"in": "in,", "out": "out,", "pfc": "PFC", "ecn": "ECN", "cpu": "CPU", "fcs": "FCS",
          "neighbor": "neighbour",
          "ifindex": "number of the port (ifIndex)"}


def scaled(value: Optional[float], unit: str) -> str:
    """"398 Gbit/s", "120 TB": three digits are enough to compare"""
    if value is None:
        return "—"
    if abs(value) < 1:
        return "0"
    for prefix in ("", "k", "M", "G", "T"):
        if abs(value) < 999.5:
            break
        value /= 1000
    else:
        prefix = "P"
    digits = 0 if not prefix or abs(value) >= 99.95 else 1 if abs(value) >= 9.995 else 2
    text = f"{value:.{digits}f}"
    return f"{text.rstrip('0').rstrip('.') if digits else text} {prefix}{unit}".strip()


def speed_text(bits: Optional[float]) -> str:
    """400G"""
    return scaled(bits, "").replace(" ", "") if bits else ""


def value_name(name: str) -> str:
    """"Port in, packets" of switch_port_in_packets_total"""
    if name.startswith("switch_own_"):
        return "Own path: " + name[len("switch_own_"):]
    words = re.sub(r"_(total|dbm|celsius|percent|volts|ma|bits_per_second|bytes)$", "", name)
    words = re.sub(r"^switch_memory_all$", "memory_total", words)
    words = re.sub(r"^switch_", "", words).split("_")
    words = [w for n, w in enumerate(words) if not (w == "info" and n == len(words) - 1)]
    # "Port in, packets", but "Optic in power"
    text = " ".join(w if w in ("in", "out") and words[0] == "optic" else _WORDS.get(w, w)
                    for w in words)
    return text[:1].upper() + text[1:]


def number_text(value: Any) -> str:
    if not isinstance(value, (int, float)) or value != value:
        return "—"
    if abs(value) >= 1000 or value == int(value):
        return f"{value:,.0f}"
    return f"{value:.2f}".rstrip("0").rstrip(".")


_INSIDE = re.compile(r"(lo|irb|bvi|vlan|gre?-|gre?\d|tunnel|lt-|mt-|pim|vtep|vxlan|nve|dsc|tap|esi|fti|"
                     r"jsrv|null)", re.I)


class PortLine(NamedTuple):
    """A port of a switch: the counters of it that came. None: it sends none."""
    port: str
    up: Optional[bool]
    speed: Optional[float]          # bit/s
    beside: str
    in_bits: Optional[float]        # a second, as in the next ones
    out_bits: Optional[float]
    in_packets: Optional[float]
    out_packets: Optional[float]
    drops: Optional[float]
    more_drops: float               # a second, now
    errors: Optional[float]
    more_errors: float
    totals: Dict[str, float]        # {"in_packets_total": …}
    at: Optional[float] = None      # when its last value was stored, on the server's clock

    @property
    def inside(self) -> bool:
        """It is up and has nothing to tell: lo0, irb and others that are only
        inside of the switch. Some send zeros when the collector starts."""
        return bool(self.up) and not self.beside and (not self.totals or (
            not any(self.totals.values()) and bool(_INSIDE.match(self.port))))

    @property
    def busy(self) -> bool:
        return not self.inside and bool(self.up or any(self.totals.values()))


class QueueLine(NamedTuple):
    port: str
    queue: str
    out_bits: Optional[float]
    out_packets: Optional[float]
    drops: Optional[float]
    more_drops: float
    marked: Optional[float]         # with ECN
    used: Optional[float]           # bytes that wait
    at: Optional[float] = None


class NeighborLine(NamedTuple):
    protocol: str
    neighbor: str
    up: bool
    at: Optional[float] = None


class Overview(NamedTuple):
    ports: List[PortLine]
    queues: List[QueueLine]
    neighbors: List[NeighborLine]
    text: str
    level: str                      # "good" or "bad"


def natural(name: str) -> List[Any]:
    """et-0/0/9 comes before et-0/0/10"""
    return [(0, int(p), "") if p.isdigit() else (1, 0, p.lower())
            for p in re.split(r"(\d+)", name) if p]


def _sum(values: Iterable[Optional[float]]) -> Optional[float]:
    have = [v for v in values if v is not None]
    return sum(have) if have else None


def overview(said: Dict[str, Any]) -> Overview:
    """The values of a switch as somebody at a switch wants to see them"""
    ports: Dict[str, Dict[str, Any]] = {}
    queues: Dict[Tuple[str, str], Dict[str, Any]] = {}
    neighbors = []
    times: Dict[Any, float] = {}        # {port, or (port, queue): when its last value came}
    for row in said.get("values") or ():
        name, labels, value = row.get("name") or "", row.get("labels") or {}, row.get("value")
        port = labels.get("port") or ""
        whose = (port, labels.get("queue") or "") if name.startswith("switch_queue_") else port
        times[whose] = max(times.get(whose) or 0, row.get("time") or 0)
        if name == "switch_session_up":
            neighbors.append(NeighborLine(labels.get("protocol") or "", labels.get("neighbor") or "",
                                          bool(value), row.get("time")))
        elif name == "switch_neighbor_info" and port:
            ports.setdefault(port, {})["beside"] = _beside(labels)
        elif name.startswith("switch_queue_") and port:
            queues.setdefault((port, labels.get("queue") or ""), {})[name[13:]] = \
                (value, row.get("rate"))
        elif name.startswith("switch_port_") and port:
            ports.setdefault(port, {})[name[12:]] = (value, row.get("rate"))

    def of(values, key, rate=False):
        found = values.get(key, (None, None))
        return found[1] if rate else found[0]

    def bits(values, key):
        a_second = of(values, key, True)
        return None if a_second is None else a_second * 8
    lost_there: Dict[str, List[Tuple[Optional[float], Optional[float]]]] = {}
    queue_lines = []
    for (port, queue), has in queues.items():
        lost_there.setdefault(port, []).append(has.get("dropped_packets_total", (None, None)))
        queue_lines.append(QueueLine(
            port, queue, bits(has, "out_bytes_total"), of(has, "out_packets_total", True),
            of(has, "dropped_packets_total"), of(has, "dropped_packets_total", True) or 0,
            of(has, "ecn_marked_packets_total"), of(has, "used_bytes"),
            times.get((port, queue)) or None))
    port_lines = []
    for port, has in ports.items():
        # The drops of the port have those of its queues in them.
        drops = [has[k] for k in ("in_discards_total", "out_discards_total") if k in has] \
            or lost_there.get(port, [])
        errors = [has[k] for k in ("in_errors_total", "out_errors_total") if k in has]
        port_lines.append(PortLine(
            port, None if "up" not in has else bool(of(has, "up")), of(has, "speed_bits_per_second"),
            has.get("beside", ""), bits(has, "in_bytes_total"), bits(has, "out_bytes_total"),
            of(has, "in_packets_total", True), of(has, "out_packets_total", True),
            _sum(v for v, _r in drops), _sum(r for _v, r in drops) or 0,
            _sum(v for v, _r in errors), _sum(r for _v, r in errors) or 0,
            {k: v[0] for k, v in has.items() if k.endswith("_total")}, times.get(port) or None))
    port_lines.sort(key=lambda p: natural(p.port))
    queue_lines.sort(key=lambda q: (natural(q.port), natural(q.queue)))
    neighbors.sort(key=lambda n: (n.up, n.protocol, natural(n.neighbor)))
    return Overview(port_lines, queue_lines, neighbors, *_in_words(port_lines, neighbors))


def _in_words(ports: List[PortLine], neighbors: List[NeighborLine]) -> Tuple[str, str]:
    """What there is to know at once: (text, "good" or "bad")"""
    known = [p for p in ports if p.up is not None and not p.inside]
    parts, bad = [], []
    if known:
        up = sum(bool(p.up) for p in known)
        parts.append(f"{up} of {len(known)} ports up")
    for protocol in sorted({n.protocol for n in neighbors}):
        some = [n for n in neighbors if n.protocol == protocol]
        down = [n.neighbor for n in some if not n.up]
        parts.append(f"{len(some) - len(down)} of {len(some)} {protocol} neighbours up")
        if down:
            bad.append(f"{protocol} is down to {_and_more(down)}")
    for what, more in (("Packets are dropped now at", "more_drops"),
                       ("Errors rise now at", "more_errors")):
        now = sorted((p for p in ports if getattr(p, more) > 0), key=lambda p: -getattr(p, more))
        if now:
            bad.append(f"{what} {_and_more([p.port for p in now])}")
    if any(p.drops is not None for p in ports) and not any(p.more_drops > 0 for p in ports):
        parts.append("no drops now")
    return ". ".join(bad + [", ".join(parts)] * bool(parts)), "bad" if bad else "good"


def _and_more(names: List[str]) -> str:
    return ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")


def clock(at: Optional[float], span: float = 0) -> str:
    """16:12:08 on the clock of this computer, with its day when that is not
    clear: in a time of more than 12 hours, or not today."""
    if not at:
        return "—"
    then, now = time.localtime(at), time.localtime()
    if span <= 43200 and then[:3] == now[:3]:
        return time.strftime("%H:%M:%S", then)
    return time.strftime("%d %b %H:%M:%S", then).lstrip("0")


def _beside(labels: Dict[str, str]) -> str:
    """What a cable goes to: "switch-b, et-0/0/1" """
    who = labels.get("neighbor") or ""
    who = who if re.fullmatch(r"[\d.]+|.*:.*", who) else who.split(".")[0]
    return ", ".join(filter(None, (
        who, labels.get("neighbor_port_name") or labels.get("neighbor_port"))))


def where_text(name: str, labels: Dict[str, str]) -> str:
    """Where a value is from, short: "et-0/0/1, queue 3", "BGP 10.0.0.2" """
    if name == "switch_neighbor_info" and labels.get("port"):
        return f"{labels['port']} to {_beside(labels)}"
    clear = [labels[k] for k in ("port", "component") if labels.get(k)] + [
        " ".join(filter(None, (labels.get("protocol"), labels.get("neighbor"))))]
    known = ("port", "component", "protocol", "neighbor", "path", "source")
    more = sorted((k not in ("queue", "priority"), k, v) for k, v in labels.items()
                  if v and k not in known)
    return ", ".join(filter(None, clear + [f"{k.replace('_', ' ')} {v}" for _n, k, v in more]))


def value_rows(said: Dict[str, Any], ahead: float = 0) -> List[Tuple[str, str, str, str, str, str]]:
    """[(what, where, value, per second, time, name in the database)]. `ahead`:
    how much the clock of this computer is ahead of that of the server."""
    out = []
    for row in said.get("values") or ():
        name, labels = row.get("name") or "", dict(row.get("labels") or {})
        if name.endswith("_up"):
            value = "up" if row.get("value") else "down"
        elif name.endswith("_info"):
            value = "connected" if name == "switch_neighbor_info" else ""
        else:
            unit = next((u for end, u in _UNITS if name.endswith(end)), "")
            value = scaled(row.get("value"), unit) if unit == "bit/s" else " ".join(
                filter(None, (number_text(row.get("value")), unit)))
        out.append((value_name(name), where_text(name, labels), value,
                    number_text(row["rate"]) if row.get("rate") is not None else "",
                    clock(row["time"] + ahead) if row.get("time") else "—", name))
    return out


# ─── the report of a test ────────────────────────────────────────────────────

class Test(NamedTuple):
    """Streams with the same ends that ran at the same time. A switch can't
    tell them apart, so they are counted together."""
    server: str
    port: str
    streams: List[Dict[str, Any]]
    ends_at: Optional[float]        # time.monotonic(), None while it runs
    began_at: float

    @property
    def title(self) -> str:
        names = list(dict.fromkeys(str(s["name"]) for s in self.streams))
        if len(names) == 1:
            return f'Stream "{names[0]}"'
        return f'{len(names)} streams: ' + ", ".join(names[:3]) + ("…" if len(names) > 3 else "")


def tests_of(answers: Dict[str, Tuple[float, Dict[str, Any]]]) -> List[Test]:
    """The tests of all servers, the newest first. `answers`: {server: (when
    it answered, its answer of /api/telemetry/tests)}."""
    found = []
    for server, (at, said) in answers.items():
        groups: Dict[Tuple[str, str, str, str], List[Dict[str, Any]]] = {}
        for one in said.get("tests") or ():
            one = {**one, "began_at": at - one["began_ago"],
                   "ends_at": None if one.get("ended_ago") is None else at - one["ended_ago"]}
            groups.setdefault((one["port"], one.get("to_url") or "", one.get("to_port") or "",
                               one.get("unit") or ""), []).append(one)
        for (port, _url, _to, _unit), streams in groups.items():
            together: List[Dict[str, Any]] = []
            until: Optional[float] = None
            for one in sorted(streams, key=lambda s: s["began_at"]):
                if together and until is not None and one["began_at"] >= until:
                    found.append(_test(server, port, together))
                    together = []
                ends = one["ends_at"]
                until = ends if not together else \
                    None if ends is None or until is None else max(until, ends)
                together.append(one)
            if together:
                found.append(_test(server, port, together))
    return sorted(found, key=lambda t: -t.began_at)


def _test(server: str, port: str, streams: List[Dict[str, Any]]) -> Test:
    ends = [s["ends_at"] for s in streams]
    return Test(server, port, list(streams), None if None in ends else max(ends),
                min(s["began_at"] for s in streams))


def report_body(test: Test, answers: Dict[str, Tuple[float, Dict[str, Any]]],
                names: Dict[str, str], everything: Iterable[Test] = ()) -> Dict[str, Any]:
    """What the collector has to know for the report."""
    from utils.server_login import same_server
    now = time.monotonic()
    first = test.streams[0]
    to_url = first.get("to_url") or test.server
    receiver = next((s for s in answers if s == to_url or same_server(s, to_url)), "")
    own = {s: said.get("server") or names.get(s) or host_of(s) for s, (_at, said) in answers.items()}

    def end(server: str, port: str) -> Dict[str, Any]:
        said = answers.get(server, (0, {}))[1]
        return {"server": own.get(server) or host_of(to_url), "port": port,
                "neighbors": (said.get("neighbors") or {}).get(port) or []}
    ends = {(test.server, test.port), (receiver, first.get("to_port") or "")}
    beside = sorted({str(s["name"]) for other in everything if other is not test
                     for s in other.streams
                     if ends & {(other.server, other.port), (_receiver(s, other, answers),
                                                             s.get("to_port") or "")}
                     and (test.ends_at is None or s["began_at"] < test.ends_at)
                     and (s["ends_at"] is None or s["ends_at"] > test.began_at)})
    return {
        "streams": [{"name": s["name"], "sent": s["sent"], "received": s["received"],
                     "too_slow": s.get("too_slow"), "unit": s.get("unit"),
                     "frame_size": s.get("frame_size"), "same_size": s.get("same_size"),
                     "began_ago": round(now - s["began_at"], 2),
                     "ended_ago": None if s["ends_at"] is None else round(now - s["ends_at"], 2)}
                    for s in test.streams],
        "from": end(test.server, test.port), "to": end(receiver, first.get("to_port") or ""),
        "beside": beside}


def _receiver(stream, test, answers) -> str:
    from utils.server_login import same_server
    url = stream.get("to_url") or test.server
    return next((s for s in answers if s == url or same_server(s, url)), "")


def span_text(seconds: float) -> str:
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds} second{'s' * (seconds != 1)}"
    minutes, rest = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} minute{'s' * (minutes != 1)}" if not rest else f"{minutes} min {rest} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if minutes else f"{hours} hour{'s' * (hours != 1)}"


def test_title(test: Test, now: Optional[float] = None) -> str:
    """'Stream "storage", 10 minutes'"""
    now = time.monotonic() if now is None else now
    ends = now if test.ends_at is None else test.ends_at
    return f"{test.title}, {span_text(max(0, ends - test.began_at))}"


def ended_text(test: Test, now: Optional[float] = None) -> str:
    now = time.monotonic() if now is None else now
    return "runs now" if test.ends_at is None else f"ended {ago_text(max(0, now - test.ends_at))}"


def count_text(count: Optional[float]) -> str:
    return "not measured" if count is None else f"{count:,.0f}"


def report_text(title: str, when: str, report: Dict[str, Any]) -> str:
    """For the clipboard"""
    lines = [title, when, "", report.get("verdict") or "", ""]
    for step in report.get("steps") or ():
        line = f"{step['name']}: {count_text(step['count'])}" + (
            f" {step['unit']}" if step["count"] is not None else "")
        if step.get("port"):
            line += f" ({step['port']})"
        if step.get("fewer"):
            line += f", {step['fewer']:,.0f} fewer: {step.get('why') or ''}"
        elif step.get("other"):
            line += ", with other traffic"
        lines.append(line.rstrip(": "))
    lines.append("")
    lines += [f"{f['name']}: {f['text']}" for f in report.get("facts") or ()]
    lines += [str(n) for n in report.get("notes") or ()]
    return "\n".join(line for line in lines if line is not None).strip() + "\n"


_FILE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>{title}</title><style>
body{{font:15px/1.5 -apple-system,"Segoe UI",Roboto,Arial,sans-serif;color:#111827;background:#fff;
margin:32px auto;max-width:1080px;padding:0 20px}}h1{{font-size:24px;margin:0}}h2{{font-size:17px;
margin:28px 0 8px}}p.when{{color:#4b5563;margin:4px 0 18px}}.verdict{{border:1px solid #cbd5e1;
border-radius:8px;padding:12px 16px;font-size:17px;font-weight:600}}.bad{{background:#fef3f2;
border-color:#f4c7c3;color:#b42318}}.ok{{background:#f0fdf4;border-color:#bbf7d0;color:#166534}}
.warn{{background:#fffbeb;border-color:#fde68a;color:#92600a}}table{{border-collapse:collapse;
width:100%}}td,th{{text-align:left;padding:6px 12px 6px 0;border-bottom:1px solid #e5e7eb;
vertical-align:top}}td.n,th.n{{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}}
</style></head><body>
"""


def report_file(title: str, when: str, report: Dict[str, Any], body: Dict[str, Any],
                streams: List[Dict[str, Any]], made: str) -> str:
    """The report as one HTML file: counts, times, settings of the streams."""
    def e(text):
        return html.escape(str(text))

    def table(rows, head=()):
        out = "<table>"
        if head:
            out += "<tr>" + "".join(f"<th{' class=n' if h in _NUMBERS else ''}>{e(h)}</th>"
                                    for h in head) + "</tr>"
        for row in rows:
            out += "<tr>" + "".join(
                f"<td{' class=n' if head and head[n] in _NUMBERS else ''}>{e(cell)}</td>"
                for n, cell in enumerate(row)) + "</tr>"
        return out + "</table>"
    level = report.get("level") if report.get("level") in ("ok", "warn", "bad") else ""
    out = [_FILE.format(title=e(title)), f"<h1>{e(title)}</h1><p class=when>{e(when)}</p>",
           f"<div class='verdict {level}'>{e(report.get('verdict') or '')}</div>",
           "<h2>The way of the packets</h2>", table([(
               s["name"], s.get("port") or "", count_text(s["count"]) + (
                   f" {s['unit']}" if s["count"] is not None and s["unit"] != "packets" else ""),
               f"{s['fewer']:,.0f}" if s.get("fewer") else "",
               s.get("why") or ("With other traffic" if s.get("other") else ""))
               for s in report.get("steps") or ()], ("", "Port", "Count", "Fewer", "Why")),
           "<h2>More</h2>", table([(f["name"], f["text"]) for f in report.get("facts") or ()])]
    out += [f"<p>{e(n)}</p>" for n in report.get("notes") or ()]
    out += ["<h2>Counts of netgen</h2>", table([(
        s["name"], f"{s['sent']:,.0f}",
        "not counted" if s["received"] is None else f"{s['received']:,.0f}", s.get("unit") or "",
        span_text(s["began_ago"] - (s["ended_ago"] or 0))) for s in body["streams"]],
        ("Stream", "Sent", "Received", "Unit", "Ran for")),
        table([(f"Sent from {body['from'].get('server')}", body["from"].get("port") or ""),
               (f"Received by {body['to'].get('server')}", body["to"].get("port") or "not chosen")])]
    for one in streams:
        if one.get("settings"):
            out += [f"<h2>Settings of {e(one['name'])}</h2>",
                    table([(k.replace("_", " "), v) for k, v in sorted(one["settings"].items())])]
    return "".join(out) + f"<p class=when>{e(made)}</p></body></html>\n"


_NUMBERS = ("Count", "Fewer", "Sent", "Received")


def file_name(test: Test) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", str(test.streams[0]["name"])).strip("-.") or "test"
    return f"netgen-report-{name[:60]}-{time.strftime('%Y%m%d-%H%M')}.html"


def values_path(switch_id: str) -> str:
    return f"/api/telemetry/switches/{quote(switch_id, safe='')}/values"


KIND_NAMES = [(key, name) for key, name, _values in KINDS]
