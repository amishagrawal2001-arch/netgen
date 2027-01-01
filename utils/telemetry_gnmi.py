"""What the collector asks a switch for over gNMI, and what comes back.

Telegraf does the talking. Here is what netgen adds to it: which paths are
behind "Port counters and errors", one name for a value whatever the maker of
the switch calls it, a test before a switch is saved, and the errors in words
that say what to do.
"""
from __future__ import annotations

import json
import re
import socket
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

DEFAULT_EVERY = 10          # seconds between two values
EVERY = (2, 5, 10, 30, 60)
DEFAULT_PORT = 32767
ENCRYPTIONS = ("none", "tls", "tls-unchecked")

# What the user can choose: (key, name, what Telegraf has to have in the end:
# any of these values).
KINDS = (
    ("ports", "Port counters and errors", ("switch_port_in_packets_total",
                                           "switch_port_in_bytes_total")),
    ("drops", "Drops", ("switch_queue_dropped_packets_total",
                        "switch_port_out_discards_total")),
    ("queues", "Queues, PFC and ECN", ("switch_queue_out_packets_total",
                                       "switch_queue_out_bytes_total",
                                       "switch_pfc_in_frames_total")),
    ("sessions", "BGP, OSPF, IS-IS neighbours", ("switch_session_up",)),
    ("optics", "Optics: power, temperature", ("switch_optic_in_power_dbm",
                                              "switch_optic_out_power_dbm",
                                              "switch_optic_temperature_celsius")),
    ("system", "CPU and memory", ("switch_cpu_percent", "switch_memory_used_bytes",
                                  "switch_memory_percent")),
)
KIND_NAMES = {key: name for key, name, _values in KINDS}
# What of it is stored now, of all switches
ARRIVES = ('count by (switch, __name__, protocol) ({switch!="", __name__=~"'
           + "|".join(value for _key, _name, values in KINDS for value in values) + '"})')
DEFAULT_KINDS = ("ports", "drops", "queues", "sessions")

_PROTOCOL = "/network-instances/network-instance/protocols/protocol"
BGP_STATE = _PROTOCOL + "/bgp/neighbors/neighbor/state/session-state"
_QUEUES = ("queue", "/qos/interfaces/interface/output/queues/queue/state")
# {kind: [(what it is, path)]}. All of them are asked for in the test; what the
# switch does not have is left out afterwards.
PATHS: Dict[str, List[Tuple[str, str]]] = {
    # For every switch: which port is which, and who is on its other side.
    "": [
        ("port", "/interfaces/interface/state/oper-status"),
        ("port", "/interfaces/interface/state/ifindex"),
        ("neighbor", "/lldp/interfaces/interface/neighbors/neighbor/state"),
        ("host", "/lldp/state/system-name"),
        ("host", "/system/state/hostname"),
    ],
    "ports": [("port", "/interfaces/interface/state/counters")],
    "drops": [("port", "/interfaces/interface/state/counters"), _QUEUES],
    "queues": [
        _QUEUES,
        ("port", "/interfaces/interface/ethernet/state/counters"),
        ("pfc", "/qos/interfaces/interface/input/priority-group/state"),
    ],
    "sessions": [
        ("session", BGP_STATE),
        ("session", _PROTOCOL + "/ospfv2/areas/area/interfaces/interface/neighbors"
                                "/neighbor/state/adjacency-state"),
        ("session", _PROTOCOL + "/isis/interfaces/interface/levels/level/adjacencies"
                                "/adjacency/state/adjacency-state"),
    ],
    "optics": [
        ("optic", "/components/component/transceiver/physical-channels/channel/state"),
        ("optic", "/components/component/transceiver/state"),
        ("optic", "/components/component/state/temperature"),
    ],
    "system": [
        ("cpu", "/components/component/cpu/utilization/state"),
        ("cpu", "/system/cpus/cpu/state"),
        ("memory", "/components/component/state/memory"),
        ("memory", "/system/memory/state"),
    ],
}

# A switch sends its values one after the other. Some send only some 40 messages
# a second on a connection, however fast the network is: when they are asked for
# more, a queue grows in the switch, and what comes is older every minute. So the
# counts have a connection of their own, and what changes rarely is asked for
# less often. {part: how many seconds are at least between two values}
PARTS = {"counts": 1, "links": 15, "rest": 30}


def part_of(what: str, path: str) -> str:
    if what in ("queue", "pfc") or what == "port" and path.endswith("/counters"):
        return "counts"
    return "links" if what in ("session", "own") or path.endswith("/oper-status") else "rest"


def pace_of(what: str, path: str, every: int) -> int:
    """In how many seconds a value comes again. `every`: what the user chose."""
    return every if what == "own" else max(every, PARTS[part_of(what, path)])


def slowest_of(switch: Dict[str, Any]) -> int:
    return max(switch["every"], *PARTS.values())


# Runs inside Telegraf for every value. {} brackets stay as they are: this is
# not a format string.
NORMALIZE = r'''
load("time.star", "time")

PORT = {
    "in_pkts": "in_packets_total", "out_pkts": "out_packets_total",
    "in_octets": "in_bytes_total", "out_octets": "out_bytes_total",
    "in_errors": "in_errors_total", "out_errors": "out_errors_total",
    "in_discards": "in_discards_total", "out_discards": "out_discards_total",
    "in_fcs_errors": "in_fcs_errors_total", "in_crc_errors": "in_fcs_errors_total",
    "in_mac_pause_frames": "in_pause_frames_total",
    "out_mac_pause_frames": "out_pause_frames_total",
    "in_pause_frames": "in_pause_frames_total", "out_pause_frames": "out_pause_frames_total",
    "ifindex": "ifindex",
}
QUEUE = {
    "transmit_pkts": "out_packets_total", "transmit_octets": "out_bytes_total",
    "pkts": "out_packets_total", "bytes": "out_bytes_total",
    "dropped_pkts": "dropped_packets_total", "dropped_octets": "dropped_bytes_total",
    "ecn_marked_pkts": "ecn_marked_packets_total", "ecn_ce_packets": "ecn_marked_packets_total",
    "avg_queue_len": "used_bytes_average", "max_queue_len": "used_bytes_most",
    "cur_buffer_occupancy": "used_bytes", "peak_buffer_occupancy": "used_bytes_most",
}
# Some switches count drops by their cause only.
CAUSES = ["tail_drop_pkts", "red_drop_pkts", "rl_drop_pkts", "wred_dropped_pkts"]
OPTIC = {
    "input_power": "in_power_dbm", "output_power": "out_power_dbm",
    "laser_bias_current": "bias_current_ma", "supply_voltage": "supply_volts",
    "laser_temperature": "laser_temperature_celsius",
}
UP = ["UP", "ESTABLISHED", "FULL"]


def number(value):
    kind = type(value)
    if kind == "int" or kind == "float":
        return value
    if kind == "bool":
        return 1 if value else 0
    if kind != "string" or not value:
        return None
    plain = value[1:] if value[0] in "+-" else value
    whole, point, rest = plain.partition(".")
    if not whole.isdigit() or (point and not rest.isdigit()):
        return None
    return float(value) if point else int(value)


def leaf(key):
    return key.split("/")[-1]


def bare(value):
    """ESTABLISHED of openconfig-bgp:ESTABLISHED"""
    return str(value).split(":")[-1].upper()


def made(name, tags, fields, at):
    if not fields:
        return []
    out = Metric(name)
    for key, value in tags.items():
        if value:
            out.tags[key] = value
    for key, value in fields.items():
        out.fields[key] = value
    out.time = at
    return [out]


def first(tags, names):
    for name in names:
        if tags.get(name):
            return tags[name]
    return ""


def summed(key, part, value):
    """The sum of what came for the key so far, each part in its last value."""
    parts = state.setdefault(key, {})
    parts[part] = value
    return sum_of(parts.values())


def sum_of(values):
    total = 0
    for value in values:
        total += value
    return total


def kept(key, fields):
    """With what came before. Some switches send a counter again only when it
    isn't zero, or when it has changed: it would be missing after a minute."""
    known = state.setdefault(key + "|kept", {})
    known.update(fields)
    return dict(known)


def came(metric, tags):
    """How many values have come for a port so far, and when the last one did:
    it shows what is missing. Some switches send the counters of a port one by
    one, so those of the same moment are one value."""
    now = time.now().unix_nano
    of = metric.time if metric.time > 0 else now
    one = state.setdefault("%s|%s|came" % (tags["switch"], tags["port"]), {"of": 0, "count": 0})
    if of - one["of"] > 400000000 or of - one["of"] < -400000000:
        one["of"], one["count"], one["at"] = of, one["count"] + 1, now / 1000000000.0
    return made("switch_seen", tags, {"updates_total": one["count"],
                                      "updated_time_seconds": one["at"]}, metric.time)


def port(metric, switch):
    name = first(metric.tags, ["name", "interface_id", "interface_name"])
    tags = {"switch": switch, "port": name}
    fields, queues = {}, {}
    for key, value in metric.fields.items():
        short, count = leaf(key), number(value)
        if short == "oper_status":
            fields["up"] = 1 if bare(value) == "UP" else 0
        elif count == None:
            continue
        elif short == "high_speed":     # in Mbit/s
            fields["speed_bits_per_second"] = int(count * 1000000)
        elif "queue" in key or metric.tags.get("queue_number"):
            queues[short] = count
        elif short in PORT:
            fields[PORT[short]] = count
        else:
            for way in ["in", "out"]:
                if short in [way + "_unicast_pkts", way + "_multicast_pkts", way + "_broadcast_pkts"]:
                    fields[way + "_sum"] = summed("%s|%s|%s" % (switch, name, way), short, count)
    for way in ["in", "out"]:
        total = fields.pop(way + "_sum", None)
        have = "%s|%s|has_%s" % (switch, name, way)
        if way + "_packets_total" in fields:
            state[have] = True
        elif total != None and not state.get(have):
            fields[way + "_packets_total"] = total
    counts = {key: value for key, value in fields.items() if key.endswith("_total")}
    known = kept("%s|%s" % (switch, name), counts) if counts else {}
    counted = "in_packets_total" in fields or "out_packets_total" in fields
    if counted:
        fields.update(known)
    out = made("switch_port", tags, fields, metric.time)
    if counted:
        out += came(metric, tags)
    if queues:
        out += queue_of(metric, switch, queues)
    return out


def queue_of(metric, switch, counts):
    tags = {
        "switch": switch,
        "port": first(metric.tags, ["interface_id", "interface_name", "name"]),
        "queue": first(metric.tags, ["queue_number", "queue_id"]),
    }
    if not tags["queue"]:
        # The queue is "name" too when the port has another key.
        tags["queue"] = metric.tags.get("name", "") if tags["port"] != metric.tags.get("name") else ""
    fields = {}
    for short, count in counts.items():
        if short in QUEUE:
            fields[QUEUE[short]] = count
        elif short in CAUSES and "dropped_pkts" not in counts:
            fields["dropped_packets_total"] = summed(
                "%s|%s|%s|drops" % (switch, tags["port"], tags["queue"]), short, count)
    if fields:
        fields = kept("%s|%s|%s" % (switch, tags["port"], tags["queue"]), fields)
    return made("switch_queue", tags, fields, metric.time)


def session(metric, switch):
    path = metric.tags.get("path", "")
    protocol = "BGP" if "/bgp" in path else "IS-IS" if "/isis" in path else "OSPF"
    out = []
    for key, value in metric.fields.items():
        if leaf(key) not in ["session_state", "adjacency_state"]:
            continue
        out += made("switch_session", {
            "switch": switch, "protocol": protocol,
            "neighbor": first(metric.tags, ["neighbor_address", "router_id", "neighbor_id",
                                            "system_id", "neighbor"]),
            "level": metric.tags.get("level_number", ""),
            "port": metric.tags.get("interface_id", ""),
        }, {"up": 1 if bare(value) in UP else 0}, metric.time)
    return out


def neighbor(metric, switch):
    said = {}
    for key, value in metric.fields.items():
        said[leaf(key)] = str(value)
    port = first(metric.tags, ["name", "interface_name"])
    key = "%s|%s|%s|neighbor" % (switch, port, metric.tags.get("id", ""))
    known = state.setdefault(key, {})
    known.update(said)
    if not known.get("system_name") and not known.get("chassis_id"):
        return []
    return made("switch_neighbor", {
        "switch": switch, "port": port,
        "neighbor": known.get("system_name") or known.get("chassis_id"),
        "neighbor_port": known.get("port_id", ""),
        "neighbor_port_name": known.get("port_description", ""),
        "neighbor_address": known.get("management_address", ""),
        "neighbor_about": known.get("system_description", "").strip().split("\n")[0][:120],
    }, {"info": 1}, metric.time)


def optic(metric, switch):
    fields = {}
    path = metric.tags.get("path", "")
    for key, value in metric.fields.items():
        short, count = leaf(key), number(value)
        if count == None:
            continue
        for name, ours in OPTIC.items():
            if key == name or key.endswith(name + "/instant") or short == name:
                fields[ours] = count
        if short == "instant":
            for name, ours in OPTIC.items():
                if path.endswith("/" + name.replace("_", "-")):
                    fields[ours] = count
            if path.endswith("/temperature") or "temperature/" in key:
                fields["temperature_celsius"] = count
        elif short in ["temperature", "module_temperature"]:
            fields["temperature_celsius"] = count
    return made("switch_optic", {
        "switch": switch, "component": first(metric.tags, ["name", "component_name"]),
        "channel": first(metric.tags, ["index", "channel_index"]),
    }, fields, metric.time)


def cpu(metric, switch):
    for key, value in metric.fields.items():
        count = number(value)
        if count != None and (leaf(key) == "instant" or leaf(key) == "total") and (
            "total" in key or "total" in metric.tags.get("path", "") or leaf(key) == "instant"):
            if "total" not in key and "/system/cpus" in metric.tags.get("path", ""):
                continue
            return made("switch_cpu", {
                "switch": switch, "cpu": first(metric.tags, ["name", "index"])},
                {"percent": count}, metric.time)
    return []


def memory(metric, switch):
    fields = {}
    for key, value in metric.fields.items():
        short, count = leaf(key), number(value)
        if count == None:
            continue
        if short in ["utilized", "used"]:
            fields["used_bytes"] = count
        elif short in ["available", "free"]:
            fields["free_bytes"] = count
        elif short == "physical":
            fields["all_bytes"] = count
    if not [value for value in fields.values() if value]:
        return []       # optics and others that have no memory say 0
    return made("switch_memory", {
        "switch": switch, "component": first(metric.tags, ["name", "component_name"])},
        fields, metric.time)


def pfc(metric, switch):
    fields = {}
    for key, value in metric.fields.items():
        short, count = leaf(key), number(value)
        if count == None:
            continue
        if short in ["in_pfc_frames", "pfc_in_frames", "in_pause_frames"]:
            fields["in_frames_total"] = count
        elif short in ["out_pfc_frames", "pfc_out_frames", "out_pause_frames"]:
            fields["out_frames_total"] = count
    return made("switch_pfc", {
        "switch": switch, "port": first(metric.tags, ["interface_id", "interface_name", "name"]),
        "priority": first(metric.tags, ["priority", "index", "priority_group"])},
        fields, metric.time)


def host(metric, switch):
    for key, value in metric.fields.items():
        if leaf(key) in ["hostname", "system_name"]:
            return made("switch_host", {"switch": switch, "hostname": str(value)},
                        {"info": 1}, metric.time)
    return []


def own(metric, switch):
    """A path that the user gave: the names of the switch, all its keys."""
    out, tags = [], {"switch": switch}
    for key, value in metric.tags.items():
        if key not in ["switch", "source", "path", "netgen_part"]:
            tags[key.split("/")[-1] if key.split("/")[-1] not in tags else
                 key.strip("/").replace("/", "_")] = value
    fields = {}
    for key, value in metric.fields.items():
        count = number(value)
        if count != None:
            fields[key.strip("/").replace("/", "_").replace("-", "_")] = count
    out = made("switch_own", tags, fields, metric.time)
    # Telegraf gives a value to the longest path only. It may be one that the
    # ready-made data has too, which would then lack it.
    for start, kind in ALSO.items():
        if metric.tags.get("path", "").startswith(start):
            out += kind(metric, switch)
    return out


def queue(metric, switch):
    counts = {}
    for key, value in metric.fields.items():
        if number(value) != None:
            counts[leaf(key)] = number(value)
    return queue_of(metric, switch, counts)


KINDS = {
    "port": port, "queue": queue, "session": session, "neighbor": neighbor, "optic": optic,
    "cpu": cpu, "memory": memory, "pfc": pfc, "host": host, "own": own,
}
ALSO = {
    "/interfaces/interface": port, "/qos/interfaces/interface/output/queues": queue,
    "/network-instances/network-instance/protocols/protocol": session,
}


def unnamed(metric, switch):
    """A switch can send more than it was asked for, or under a shorter path:
    then Telegraf gives it an empty name, and the field has the whole path."""
    path = metric.name or (list(metric.fields.keys()) + [""])[0]
    for start, kind in ALSO.items():
        if ("/" + path.lstrip("/")).startswith(start):
            return kind(metric, switch)
    return own(metric, switch)


def late(metric, key, now):
    """How many seconds later than at its best this connection brings a value.
    The clock of the switch can be another one, so only the difference counts.
    A value can have the time of its last change: the newest of a while counts."""
    if metric.time <= 0:
        return 0
    took = (now - metric.time) / 1000000000.0
    one = state.setdefault(key + "|late", {"best": took, "since": now, "least": took,
                                           "before": took, "lasted": 0, "at": now})
    # Two clocks drift apart, by less than this second in half an hour.
    one["best"] += max(0, now - one["at"]) / 1800000000000.0
    one["at"] = now
    lasted = (now - one["since"]) / 1000000000.0
    if lasted > 15 or lasted < 0:
        # Nothing gets later than time goes by: one of the clocks was set.
        lasted = max(0, min(lasted, 60))
        if one["least"] - one["before"] > lasted + one["lasted"] + 5:
            one["best"] += one["least"] - one["before"]
        one["before"], one["least"], one["since"] = one["least"], took, now
        one["lasted"] = lasted
    one["least"] = min(one["least"], took)
    one["best"] = min(one["best"], took)
    return max(0, min(one["least"], one["before"]) - one["best"])


def apply(metric):
    switch = metric.tags.get("switch", "")
    if not switch or (metric.name and metric.name not in KINDS and "/" not in metric.name):
        return metric
    out = KINDS.get(metric.name, unnamed)(metric, switch)
    # Of what time the newest value is, by the clock of this server: once a
    # second and connection is enough.
    now, part = time.now().unix_nano, metric.tags.get("netgen_part", "")
    key = "%s|%s" % (switch, part)
    behind = late(metric, key, now)
    if state.get(key + "|seen") != now // 1000000000:
        state[key + "|seen"] = now // 1000000000
        out += made("switch_seen", {"switch": switch, "part": part}, {
            "time_seconds": now / 1000000000.0 - behind, "late_seconds": behind}, metric.time)
    return out
'''


# ─── settings ────────────────────────────────────────────────────────────────

class Wrong(ValueError):
    """A setting that can't be used; the text is for the user."""


def _text(value, what: str, most: int = 200) -> str:
    value = "" if value is None else str(value)
    if len(value) > most:
        raise Wrong(f"{what} is too long.")
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise Wrong(f"{what} has a character that can't be typed.")
    return value


def checked_address(value) -> str:
    address = _text(value, "The address", 253).strip().strip("[]")
    if not address or not re.fullmatch(r"[A-Za-z0-9.:_%-]+", address):
        raise Wrong("Give the address of the switch: an IP address or a name."
                    if not address else f"{address} is not an address.")
    return address


def checked_switch(given: Dict[str, Any], before: Optional[Dict[str, Any]] = None
                   ) -> Dict[str, Any]:
    """A switch as the settings keep it. `before`: what is known of it: a
    password that is left out stays the same."""
    before = before or {}
    name = _text(given.get("name", before.get("name")), "The name", 64).strip()
    if not name:
        raise Wrong("Give the switch a name.")
    address = checked_address(given.get("address", before.get("address")))
    try:
        port = int(given.get("port", before.get("port", DEFAULT_PORT)))
    except (TypeError, ValueError):
        port = 0
    if not 1 <= port <= 65535:
        raise Wrong("The port has to be a number from 1 to 65535.")
    encryption = given.get("encryption", before.get("encryption", "none"))
    if encryption not in ENCRYPTIONS:
        raise Wrong(f"There is no encryption {encryption!r}.")
    try:
        every = int(given.get("every", before.get("every", DEFAULT_EVERY)))
    except (TypeError, ValueError):
        every = 0
    if not 1 <= every <= 3600:
        raise Wrong("A new value every 1 to 3600 seconds is possible.")
    data = [str(k) for k in given.get("data", before.get("data", DEFAULT_KINDS)) or ()]
    unknown = [k for k in data if k not in KIND_NAMES]
    if unknown:
        raise Wrong(f"There is no data {unknown[0]!r}.")
    own = []
    for path in given.get("own_paths", before.get("own_paths")) or ():
        path = _text(path, "The path", 500).strip()
        if not path:
            continue
        if not path.startswith("/") or path.endswith("/") or " " in path:
            raise Wrong(f"{path} is not a gNMI path. One looks like this: "
                        "/interfaces/interface/state/counters")
        own.append(path)
    if not data and not own:
        raise Wrong("Choose at least one kind of data, or give a path of your own.")
    password = given.get("password")
    if password is None:
        password = before.get("password", "")
        # Else somebody could have it sent to a computer of their own.
        if password and ((address, port) != (before.get("address"), before.get("port"))
                         or encryption != "tls" and encryption != before.get("encryption")):
            raise Wrong("Type the password again: a stored one is not sent to another address, "
                        "nor with less encryption.")
    password = _text(password, "The password", 256)
    if re.search(r"@\{\w+:\w+\}", password):
        raise Wrong("This password has @{…:…} in it. Telegraf would take that as the "
                    "name of a password store, so it can't be used.")
    return {
        "name": name, "address": address, "port": port, "how": "gnmi",
        "user": _text(given.get("user", before.get("user")), "The user name", 128).strip(),
        "password": password, "encryption": encryption, "every": every,
        "data": [key for key, *_rest in KINDS if key in data], "own_paths": own,
        "started": bool(given.get("started", before.get("started", False))),
    }


def paths_for(kinds: Iterable[str], own: Iterable[str] = ()) -> List[Tuple[str, str]]:
    """[(what it is, path)] without doubles."""
    found: List[Tuple[str, str]] = []
    for kind in ("", *kinds):
        for entry in PATHS[kind]:
            if entry not in found:
                found.append(entry)
    return found + [("own", path) for path in own if ("own", path) not in found]


def guess_port(sys_descr: str) -> int:
    """The usual gNMI port of a switch, from what it says of itself."""
    said = sys_descr.lower()
    for words, port in ((("arista",), 6030), (("nx-os", "nexus"), 50051),
                        (("ios xr", "ios-xr"), 57400), (("srlinux", "sr linux", "nokia"), 57400),
                        (("sonic",), 8080)):
        if any(word in said for word in words):
            return port
    return DEFAULT_PORT


# ─── Telegraf's settings ─────────────────────────────────────────────────────

def quoted(text: Any) -> str:
    """A TOML string. Telegraf puts variables of its environment into the file
    before it reads it, so no "$" may stand there: a password can have one."""
    return json.dumps(str(text), ensure_ascii=False).replace("$", "\\u0024").replace(
        "\x7f", "\\u007f")


def host_port(address: str, port: int) -> str:
    return f"[{address}]:{port}" if ":" in address else f"{address}:{port}"


def inputs_for(switch: Dict[str, Any], paths: Iterable[Tuple[str, str]], every: int = 0) -> str:
    """The connections to a switch: one for each part of PARTS that has a path.
    One that allows a single connection only ("together") gets one for all."""
    parts: Dict[str, List[Tuple[str, str]]] = {}
    for what, path in paths:
        part = "counts" if switch.get("together") else part_of(what, path)
        parts.setdefault(part, []).append((what, path))
    return "\n".join(input_for(switch, parts[part], every, part=part)
                     for part in PARTS if part in parts)


def alias_of(switch: Dict[str, Any], part: str) -> str:
    """What Telegraf calls the connection in its log"""
    return switch["id"] if part in ("", "counts") else f"{switch['id']}.{part}"


def input_for(switch: Dict[str, Any], paths: Iterable[Tuple[str, str]], every: int = 0,
              alias: str = "", part: str = "", on_change: bool = False) -> str:
    """One gNMI connection. `every`: for all paths, else each has its pace.
    `on_change`: the switch sends a value when it changes."""
    lines = [
        "[[inputs.gnmi]]",
        f"  alias = {quoted(alias or alias_of(switch, part))}",
        f"  addresses = [{quoted(host_port(switch['address'], switch['port']))}]",
        f"  username = {quoted(switch['user'])}",
        f"  password = {quoted(switch['password'])}",
        f"  encoding = {quoted(switch.get('encoding') or 'proto')}",
        '  redial = "10s"',
        '  keepalive_time = "30s"',
        '  keepalive_timeout = "10s"',
        "  max_msg_size = \"64MB\"",
    ]
    if switch["encryption"] != "none":
        lines.append("  tls_enable = true")
    if switch["encryption"] == "tls-unchecked":
        lines.append("  insecure_skip_verify = true")
    lines += ["  [inputs.gnmi.tags]", f"    switch = {quoted(switch['name'])}",
              *([f"    netgen_part = {quoted(part)}"] if part else [])]
    for what, path in paths:
        pace = every or pace_of(what, path, switch["every"])
        origin, path = split_origin(path)
        lines += ["  [[inputs.gnmi.subscription]]", f'    name = "{what}"',
                  *([f"    origin = {quoted(origin)}"] if origin else []),
                  f"    path = {quoted(path)}",
                  *(['    subscription_mode = "on_change"'] if on_change else
                    ['    subscription_mode = "sample"', f'    sample_interval = "{pace}s"'])]
    return "\n".join(lines) + "\n"


def split_origin(path: str) -> Tuple[str, str]:
    """openconfig:/interfaces → ("openconfig", "/interfaces")"""
    found = re.match(r"^/?([a-z][\w-]*):(/.*)$", path)
    return (found[1], found[2]) if found else ("", path)


def normalizer() -> str:
    return ("[[processors.starlark]]\n"
            '  namepass = ["port", "queue", "pfc", "session", "neighbor", "optic", "cpu", '
            '"memory", "host", "own", "", "*/*"]\n'
            f"  source = '''{NORMALIZE}'''\n")


# ─── errors ──────────────────────────────────────────────────────────────────

NO_SUCH_DATA = (r"code = (InvalidArgument|NotFound|Unknown|OutOfRange)|unknown path|"
                r"[Ii]nvalid path|path.*not (found|supported)")
# (what Telegraf says, a word for programs, what to tell the user). {port} and
# {address} are filled in.
_ERRORS = (
    (r"code = Unauthenticated|not authenticated|authentication failed|[Pp]ermission denied, please"
     r"|code = PermissionDenied.*(login|password|authenticat)",
     "login_refused", "The switch refused the user name or the password."),
    (r"code = PermissionDenied", "not_allowed",
     "This user may not read the data. It needs a login that may read telemetry."),
    (r"first record does not look like a TLS handshake|tls: .*(unrecognized|oversized)|"
     r"authentication handshake failed: (EOF|.*reset)",
     "no_tls", "The switch doesn't use encryption on port {port}. Choose \"None\" for it."),
    (r"certificate|x509", "certificate",
     "This server doesn't know the certificate of the switch. Choose \"TLS, any certificate\"."),
    (r"error reading server preface: (EOF|.*reset)|connection closed before server preface|"
     r"remote error: tls|bad certificate",
     "needs_tls", "The switch ends the connection at once. It may need encryption: choose "
                  "\"TLS, any certificate\"."),
    (r"error reading server preface|frame too large|malformed HTTP|unexpected HTTP status|"
     r"code = Unimplemented",
     "not_gnmi", "Something answers on port {port}, but it is not gNMI. Is the port right?"),
    (r"connection refused", "refused",
     "Nothing answers on port {port} of the switch. Is gRPC turned on there, and is it this port?"),
    (r"produced zero addresses|no such host|[Tt]emporary failure in name|"
     r"[Nn]ame or service not known|nodename nor servname",
     "unknown_name", "This server doesn't know the name {address}. Give the IP address."),
    (r"no route to host|network is unreachable|[Hh]ost is unreachable", "no_route",
     "There is no way from this server to {address}."),
    (r"i/o timeout|deadline exceeded|timed out|handshake timeout", "silent",
     "{address} doesn't answer. Is the address right, and may this server reach it?"),
    (r"ResourceExhausted|[Tt]oo many|max.*(connection|session|stream)", "too_many",
     "The switch has no room for one more telemetry connection. End another one, or allow more."),
    (r"[Uu]nsupported encoding|encoding.*not supported", "encoding",
     "The switch can't send the data in this encoding."),
    (NO_SUCH_DATA, "no_such_data",
     "The switch refused one of the paths: it doesn't have this data."),
    (r"code = Unavailable|EOF|connection reset|broken pipe|keepalive|transport is closing",
     "lost", "The connection to the switch was lost. netgen tries again every 10 seconds."),
)


def explain(error: str, address: str = "", port: int = 0) -> Dict[str, str]:
    """{"code", "text", "said"} of an error of Telegraf."""
    said = re.sub(r"^.*?(Error in plugin: |E! )", "", error or "").strip()
    for pattern, code, text in _ERRORS:
        if re.search(pattern, said):
            return {"code": code, "said": said[:300],
                    "text": text.format(address=address, port=port)}
    return {"code": "other", "said": said[:300],
            "text": f"The switch gave an error: {said[:200]}" if said else
            "The switch sends nothing."}


def reach(address: str, port: int, seconds: float = 4.0) -> Optional[Dict[str, str]]:
    """Why the port can't be reached, or None. Telegraf itself waits without a
    word when an address does not answer."""
    try:
        with socket.create_connection((address, port), timeout=seconds):
            return None
    except socket.gaierror:
        said = "no such host"
    except (socket.timeout, TimeoutError):
        said = "i/o timeout"
    except OSError as exc:
        said = str(exc.strerror or exc)
        said = {"Connection refused": "connection refused",
                "No route to host": "no route to host"}.get(said, said)
    return explain(said, address, port)


# ─── what a test run of Telegraf printed ─────────────────────────────────────

def read_line(line: str) -> Optional[Tuple[str, Dict[str, str], Dict[str, float]]]:
    """(name, labels, values) of "> name,label=x value=1i,other=2 1700000000",
    without values that are text."""
    if not line.startswith("> "):
        return None
    head, _space, rest = _split_free(line[2:].strip(), " ")
    values, _space, _time = _split_free(rest, " ")
    parts = _split_all(head, ",")
    labels = {}
    for part in parts[1:]:
        key, _equal, value = _split_free(part, "=")
        labels[_plain(key)] = _plain(value)
    numbers = {}
    for part in _split_all(values, ","):
        key, _equal, value = _split_free(part, "=")
        try:
            numbers[_plain(key)] = float(value.rstrip("iu"))
        except ValueError:
            continue
    return _plain(parts[0]), labels, numbers


def _split_free(text: str, at: str) -> Tuple[str, str, str]:
    """Like partition, but not behind a backslash and not inside of quotes."""
    quoted_text = escaped = False
    for n, char in enumerate(text):
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == '"':
            quoted_text = not quoted_text
        elif char == at and not quoted_text:
            return text[:n], at, text[n + 1:]
    return text, "", ""


def _split_all(text: str, at: str) -> List[str]:
    parts = []
    while text:
        part, _found, text = _split_free(text, at)
        parts.append(part)
    return parts


def _plain(text: str) -> str:
    return re.sub(r"\\(.)", r"\1", text)


def values_of(output: str) -> List[Tuple[str, Dict[str, str], float]]:
    """[(name in Prometheus, labels, value)] of a test run."""
    found = []
    for line in output.splitlines():
        read = read_line(line)
        if read:
            name, labels, numbers = read
            found += [(f"{name}_{key}", labels, value) for key, value in numbers.items()]
    return found


def errors_of(output: str) -> Dict[str, List[str]]:
    """{alias: [what went wrong]} of a run of Telegraf."""
    found: Dict[str, List[str]] = {}
    for line in output.splitlines():
        match = re.search(r"E! \[inputs\.gnmi::([^\]]+)\] (.*)", line)
        if match:
            found.setdefault(match[1], []).append(match[2])
    return found


def is_named(path: str, said: str) -> bool:
    """Whether an error names this path, one above it or one below it."""
    path = split_origin(path)[1]
    for name in re.findall(r"/[A-Za-z][^\s,;\"']*", re.sub(r"\[[^\]]*\]", "", said)):
        name = name.rstrip("/.:)")
        if (path + "/").startswith(name + "/") or (name + "/").startswith(path + "/"):
            return True
    return False


def refused(kinds: Iterable[str], paths: Iterable[Sequence[str]]) -> List[str]:
    """Which of the kinds the switch has no path for. `paths`: those that it
    accepted in the test; none of them: there was no test."""
    accepted = {path for _what, path in paths or ()}
    return [kind for kind in kinds if accepted and not any(
        path in accepted for what, path in PATHS[kind]
        # Pause frames are with the ports, and say nothing about the queues.
        if what != "port" or kind != "queues")]


def lost_text(who: str, missing: Iterable[str], paths: Iterable[Sequence[str]]) -> str:
    """Why these kinds don't come: the switch has no such data, or it has
    nothing to say. `who`: "The switch" or "It"."""
    missing = list(missing)
    no = refused(missing, paths)
    silent = [k for k in missing if k not in no and k != "sessions"]
    parts = []
    if no:
        parts.append(f"{who} doesn't have: {'; '.join(KIND_NAMES[k] for k in no)}.")
    if silent:
        parts.append(f"{'It' if parts else who} sends nothing of: "
                     f"{'; '.join(KIND_NAMES[k] for k in silent)}.")
    if "sessions" in missing and "sessions" not in no:
        parts.append(f"{'It' if parts else who} reports no BGP, OSPF or IS-IS neighbour.")
    return " ".join(parts)


def kinds_in(names: Iterable[str]) -> List[str]:
    """Which of the kinds the names of these values belong to."""
    names = set(names)
    return [key for key, _name, wanted in KINDS if names & set(wanted)]
