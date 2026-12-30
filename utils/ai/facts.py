"""What this netgen server knows itself: its devices, protocols, streams and
ports, in few words for a language model or a person, and what is wrong with
them. The causes come from the state of the server, no model is needed."""
from __future__ import annotations

import ipaddress
import json
import logging
import re
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Tuple

logger = logging.getLogger(__name__)
Row = Dict[str, Any]


class Finding(NamedTuple):
    what: str               # one sentence
    do: List[str]           # what helps, the best one first
    sure: float             # 0 to 1
    who: str = ""           # the device or the stream


def _dict(value: Any) -> Row:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> List[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = value.split(",")
    return [str(v).strip() for v in value or () if str(v).strip()] if isinstance(value, (list, tuple)) else []


def _name(row: Row) -> str:
    return str(row.get("device_name") or row.get("device_id") or "?")


def _running(row: Row) -> bool:
    return str(row.get("status") or "").lower() in ("running", "started")


def _ours(row: Row) -> bool:
    """netgen runs it. The others are real switches that somebody added."""
    return (row.get("device_type") or "frr_container") == "frr_container"


def find(rows: Iterable[Row], wanted: Any) -> Optional[Row]:
    """The device with this id, name or address."""
    wanted = str(wanted or "").strip().lower()
    if not wanted:
        return None
    rows = list(rows)
    for key in ("device_id", "device_name", "ipv4_address", "ipv6_address", "connection_host"):
        for row in rows:
            if str(row.get(key) or "").strip().lower() == wanted:
                return row
    return None


def spoken_of(rows: Iterable[Row], text: str) -> List[Row]:
    """The devices whose names are in a question"""
    text = f" {text.lower()} "
    for sign in ",.;:!?\"'()`":
        text = text.replace(sign, " ")
    return [r for r in rows if f" {_name(r).lower()} " in text]


# ---------------------------------------------------------------- one device

def _place(row: Row) -> str:
    vlan = str(row.get("vlan") or "0")
    port = str(row.get("interface") or row.get("server_interface") or "").split(" - ")[-1].split("Port: ")[-1]
    return f"port {port or '?'}" + (f", VLAN {vlan}" if vlan not in ("", "0") else "")


def _addresses(row: Row) -> List[str]:
    return [f"{row[f'{af}_address']}/{row.get(f'{af}_mask') or size}"
            for af, size in (("ipv4", 24), ("ipv6", 64)) if row.get(f"{af}_address")]


def protocols(row: Row) -> List[Tuple[str, Optional[bool], str]]:
    """[(name, is it up, in words)]; None when that is not known"""
    said = {p.upper().replace("-", "") for p in _list(row.get("protocols"))}
    found: List[Tuple[str, Optional[bool], str]] = []
    bgp = _dict(row.get("bgp_config"))
    peers = [(af, ip) for af in ("ipv4", "ipv6") for ip in _list(bgp.get(f"bgp_neighbor_{af}"))
             if bgp.get(f"{af}_enabled") is not False]
    if peers or "BGP" in said:
        live = {str(n.get("neighbor_ip")): n for n in _rows(row.get("bgp_neighbors"))}
        words, up = [], []
        for af, ip in peers:
            state = (live.get(ip) or {}).get("state") or row.get(f"bgp_{af}_state") or "Unknown"
            up.append(state == "Established")
            words.append(f"neighbor {ip} AS {bgp.get('bgp_remote_asn') or '?'}: {state}")
        found.append(("BGP", all(up) if up else None, f"own AS {bgp.get('bgp_asn') or '?'}, " +
                      ("; ".join(words) or "no neighbor yet")))
    for name, key, area in (("OSPF", "ospf", "area_id"), ("IS-IS", "isis", "area_id")):
        config = _dict(row.get(f"{key}_config"))
        if config or name.replace("-", "") in said:
            state = str(row.get(f"{key}_state") or "Unknown")
            is_up = bool(row.get(f"{key}_established")) or state in ("Established", "Full", "Up")
            found.append((name, None if state in ("Unknown", "") and not is_up else is_up,
                          f"{state}" + (f", area {config[area]}" if config.get(area) else "")))
    dhcp = _dict(row.get("dhcp_config"))
    if dhcp or "DHCP" in said:
        mode = str(row.get("dhcp_mode") or dhcp.get("mode") or "client")
        state = str(row.get("dhcp_state") or "Unknown")
        is_up = state.lower() in (("leased", "bound") if mode == "client" else ("running", "serving"))
        found.append((f"DHCP {mode}", is_up or (None if state == "Unknown" else False), state + (
            f", got {row['dhcp_lease_ip']}" if row.get("dhcp_lease_ip") else "")))
    vxlan = _dict(row.get("vxlan_config"))
    if vxlan.get("enabled") or vxlan.get("vni"):
        state = str(row.get("vxlan_state") or "Unknown")
        found.append(("VXLAN", None if state == "Unknown" else state.lower() in ("up", "running", "configured"),
                      f"VNI {vxlan.get('vni')}: {state}"))
    return found


def _rows(value: Any) -> List[Row]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _silent_gateway(row: Row) -> List[str]:
    return [str(row[f"{af}_gateway"]) for af, key in (("ipv4", "arp_ipv4_resolved"), ("ipv6", "arp_ipv6_resolved"))
            if row.get(f"{af}_gateway") and row.get(f"{af}_address") and row.get("last_arp_check") and not row.get(key)]


def line(row: Row) -> str:
    """The device in one line"""
    if not _ours(row):
        return (f"{_name(row)}: a real {row.get('device_type')} device at {row.get('connection_host') or '?'}, "
                f"not run by netgen")
    parts = [str(row.get("status") or "Unknown"), _place(row), " ".join(_addresses(row)) or "no address"]
    for af in ("ipv4", "ipv6"):
        if row.get(f"{af}_gateway") and row.get(f"{af}_address"):
            silent = _running(row) and str(row[f"{af}_gateway"]) in _silent_gateway(row)
            parts.append(f"gateway {row[f'{af}_gateway']}" + (" (DOES NOT ANSWER)" if silent else ""))
    for name, up, words in protocols(row):
        how = "" if not _running(row) or up is None else "UP " if up else "DOWN "
        parts.append(f"{name} {how}({words})")
    return f"{_name(row)}: " + ", ".join(parts)


def _net(row: Row, af: str):
    try:
        return ipaddress.ip_interface(f"{row[f'{af}_address']}/{row.get(f'{af}_mask') or (24 if af == 'ipv4' else 64)}")
    except (KeyError, ValueError):
        return None


def of_device(row: Row, rows: Iterable[Row] = (), ports: Iterable[Row] = (),
              peers: Optional[Dict[str, Row]] = None) -> List[Finding]:
    """What is wrong with a device of netgen, the surest cause first. peers:
    what its BGP says of each neighbor, see bgp_peers()."""
    name, found = _name(row), []
    if not _running(row):
        return [Finding(f"{name} is not running (its status is {row.get('status') or 'unknown'}), so none of its "
                        "protocols can work.", [f"Start it: Devices tab, select {name}, then Start."], 1.0)]
    port = str(row.get("interface") or "").split("Port: ")[-1].split(" - ")[-1]
    state = next((p for p in ports if p.get("name") == port), None)
    if state is not None and str(state.get("operstate") or state.get("status") or "").lower() == "down":
        found.append(Finding(f"The port {port} has no link, so nothing that {name} sends can arrive.", [
            f"Check the cable or the optic of {port}, and that the port of the switch is switched on.",
            "Check that speed and FEC are the same on both sides."], .95))
    vlan = str(row.get("vlan") or "0")
    for other in rows:
        if other is row or other.get("device_id") == row.get("device_id") or not _running(other) or not _ours(other):
            continue
        if str(other.get("vlan") or "0") != vlan or other.get("interface") != row.get("interface"):
            continue
        for key, word in (("ipv4_address", "address"), ("ipv6_address", "address"), ("mac_address", "MAC address")):
            if row.get(key) and str(row[key]).lower() == str(other.get(key) or "").lower():
                both = " and ".join(sorted((name, _name(other))))
                found.append(Finding(f"{both} have the same {word} {row[key]} in the same network.",
                                     [f"Give one of them another {word}: Devices tab, Edit, then Apply."], .95))
    silent = _silent_gateway(row)
    for af in ("ipv4", "ipv6"):
        net, gateway = _net(row, af), row.get(f"{af}_gateway")
        if not net or not gateway:
            continue
        try:
            inside = ipaddress.ip_address(str(gateway)) in net.network or str(gateway).lower().startswith("fe80")
        except ValueError:
            inside = False
        if not inside:
            found.append(Finding(f"The gateway {gateway} is not in the network of {name} ({net.with_prefixlen}).", [
                "Correct the gateway or the mask: Devices tab, Edit, then Apply."], .9))
        elif str(gateway) in silent:
            tagged = f"VLAN {vlan} is allowed on the switch port" if vlan not in ("", "0") else \
                "the switch port expects packets without a VLAN"
            found.append(Finding(
                f"The gateway {gateway} does not answer {'ARP' if af == 'ipv4' else 'neighbor discovery'} from {name} "
                f"({_place(row)}).", [f"Check that {tagged}.", f"Check that {gateway} is configured and up on the other "
                                      f"side, in the network {net.network}."], .8))
    found += _of_bgp(row, name, peers or {}, silent)
    for proto, up, words in protocols(row):
        if up is not False or proto == "BGP":
            continue
        if proto == "OSPF":
            area = _dict(row.get("ospf_config")).get("area_id") or "0.0.0.0"
            found.append(Finding(f"OSPF of {name} has no full neighbor ({words}).", [
                f"Check that the other side runs OSPF on this network with the same area ({area}).",
                "Hello and dead intervals, the network type and the MTU must be the same on both sides. "
                "It stays in ExStart when the MTU differs."], .6))
        elif proto == "IS-IS":
            found.append(Finding(f"IS-IS of {name} has no neighbor ({words}).", [
                "Check that the other side runs IS-IS on this port with the same level, and the same area for level 1.",
                "The MTU must be the same on both sides."], .6))
        elif proto.startswith("DHCP"):
            why = str(row.get("dhcp_last_error") or "").strip()
            found.append(Finding(f"{proto} of {name} does not work: {why or words}.", [
                "Check that a DHCP server answers in this network, or that the switch relays to one."
                if "client" in proto else "Check its address pool: Devices tab, DHCP."], .75 if why else .5))
        elif proto == "VXLAN":
            why = str(row.get("vxlan_last_error") or "").strip()
            found.append(Finding(f"The VXLAN tunnel of {name} is not up: {why or words}.", [
                "Check that the far end of the tunnel answers a ping, and that VNI and UDP port are the same there."],
                .75 if why else .5))
    return sorted((f._replace(who=name) for f in found), key=lambda f: -f.sure)


# What FRR says in lastErrorCodeSubcode, and what helps.
_REFUSED = {
    "0202": ("The two sides don't agree about the AS numbers: {ip} is not in AS {remote}, or it expects {name} in "
             "another AS than {own}.", ["Set the remote AS of {name} to the AS of {ip}: Devices tab, BGP, Edit.",
                                        "Check on {ip} that its neighbor {me} has the AS {own}."]),
    "0203": ("{ip} has the same router ID as {name}.", ["Give {name} another address or router ID."]),
    "0206": ("{ip} does not accept the hold time of {name}.", ["Use the same timers on both sides."]),
    "0400": ("{ip} was silent for longer than the hold time, so the session ended.",
             ["Look for packet loss on the path to {ip}.", "Check whether {ip} is overloaded."]),
    "0601": ("{ip} sends more routes than are allowed.", ["Raise the limit, or let {ip} send fewer routes."]),
    "0602": ("The session is switched off on {ip} (administrative shutdown).", ["Switch it on there."]),
    "0605": ("{ip} refuses the connection of {name}.", ["Check that {me} is configured as a neighbor on {ip}."]),
}


def _of_bgp(row: Row, name: str, peers: Dict[str, Row], silent: List[str]) -> List[Finding]:
    config, found = _dict(row.get("bgp_config")), []
    live = {str(n.get("neighbor_ip")): n for n in _rows(row.get("bgp_neighbors"))}
    for af in ("ipv4", "ipv6"):
        if config.get(f"{af}_enabled") is False:
            continue
        for ip in _list(config.get(f"bgp_neighbor_{af}")):
            says = peers.get(ip) or {}
            state = says.get("bgpState") or (live.get(ip) or {}).get("state") or row.get(f"bgp_{af}_state") or "Unknown"
            if state == "Established" or ip in silent:     # that is the cause already
                continue
            words = {"ip": ip, "name": name, "me": row.get(f"{af}_address") or "its address",
                     "own": says.get("localAs") or config.get("bgp_asn"),
                     "remote": says.get("remoteAs") or config.get("bgp_remote_asn")}
            known = _REFUSED.get(str(says.get("lastErrorCodeSubcode") or ""))
            if known:
                found.append(Finding(f"BGP of {name} to {ip} is down ({state}). " + known[0].format(**words),
                                     [step.format(**words) for step in known[1]], .95))
                continue
            net = _net(row, af)
            try:
                far = net is not None and ipaddress.ip_address(ip) not in net.network
            except ValueError:
                far = False
            why = str(says.get("lastNotificationReason") or "").strip()
            do = [f"Check that BGP runs on {ip}, with the neighbor {words['me']} in AS {words['own']}.",
                  f"Check that {ip} is in AS {words['remote']}.",
                  "TCP port 179 must not be blocked between the two."]
            if far:
                do.insert(0, f"{ip} is not in the network of {name} ({net.network}): both sides need a route to "
                             "each other, and eBGP needs multihop." if net else "")
            silent_peer = state in ("Active", "Connect") and says
            found.append(Finding(f"BGP of {name} to {ip} is down ({state})" + (
                f": {why}." if why else f": {ip} does not answer on the BGP port." if silent_peer else "."), do, .7))
    return found


def bgp_peers(device_id: str, name: str) -> Dict[str, Row]:
    """{neighbor: what FRR knows of it}, {} when it can't be asked"""
    try:
        from utils import frr_docker
        manager = frr_docker.frr_manager
        manager._ensure_client()
        container = manager.client.containers.get(manager._get_container_name(device_id, name))
        done = frr_docker._exec_run_with_timeout(
            container, f"vtysh -c 'show bgp {frr_docker._bgp_vtysh_scope(device_id)} neighbors json'", timeout_sec=6.0)
        text = done.output.decode("utf-8", "replace") if isinstance(done.output, bytes) else str(done.output)
        return frr_docker._flatten_bgp_neighbors_json(json.loads(text))
    except Exception as exc:  # noqa: BLE001 - the rest is known without it
        logger.debug("[AI] BGP of %s can't be asked: %s", device_id, exc)
        return {}


# ---------------------------------------------------------------- the streams

def lost(stream: Row) -> Optional[float]:
    """Percent, None when nobody counts what arrives"""
    sent, got = stream.get("tx_count") or 0, stream.get("rx_count")
    if not sent or got is None or not stream.get("rx_interface") or stream.get("flow_tracking_enabled") is False:
        return None
    return max(0.0, (sent - got) / sent * 100)


def _really(stream: Row, part: Optional[float]) -> bool:
    """While it runs, some packets are still on their way."""
    return bool(part) and (part >= .01 or stream.get("status") != "Running")


def stream_line(stream: Row) -> str:
    parts = [str(stream.get("status") or "?"), f"from port {stream.get('interface') or '?'}"]
    if stream.get("rx_interface"):
        parts.append(f"to {stream['rx_interface']}")
    if stream.get("frame_size"):
        parts.append(f"{stream['frame_size']} byte frames")
    if stream.get("status") == "Running" and stream.get("tx_rate"):
        parts.append(f"{float(stream['tx_rate']):.0f} packets/s")
    parts.append(f"sent {stream.get('tx_count') or 0}")
    loss = lost(stream)
    if loss is None:
        parts.append("arrivals are not counted")
    else:
        parts.append(f"arrived {stream.get('rx_count') or 0}, loss {loss:.3g} %")
    return f"{stream.get('stream_name') or stream.get('stream_id')}: " + ", ".join(parts)


def of_stream(stream: Row, ports: Iterable[Row] = ()) -> List[Finding]:
    return [f._replace(who=str(stream.get("stream_name") or "")) for f in _of_stream(stream, ports)]


def _of_stream(stream: Row, ports: Iterable[Row]) -> List[Finding]:
    name, port = stream.get("stream_name") or "The stream", stream.get("interface")
    state = next((p for p in ports if p.get("name") == port), None)
    if stream.get("status") == "Running" and state is not None and state.get("operstate") == "down":
        return [Finding(f"{name} sends from port {port}, which has no link.",
                        [f"Check the cable of {port} and the port of the switch."], .95)]
    loss = lost(stream)
    if loss is None or loss < .01:
        return []
    if stream.get("rx_too_slow"):
        return [Finding(f"{name}: {loss:.3g} % were not counted, because the counter on the receiving port is too slow "
                        "for this rate. They are not lost for sure.",
                        ["Receive with DPDK: Edit Stream, or lower the rate."], .9)]
    if loss > 99.9:
        return [Finding(f"{name}: nothing arrives at {stream.get('rx_interface')}.", [
            "Check that VLAN, destination MAC and destination address lead to the receiving port.",
            "Check that the receiving port has a link, and that the switch forwards between the two ports."], .8)]
    return [Finding(f"{name} loses {loss:.3g} % of its packets.", [
        "Look for drops and errors on the ports of the switch between the two.",
        "Lower the rate: when the loss ends, a link or a policer on the way is too slow."], .6)]


# ---------------------------------------------------------------- all together

def lines(found: List[Finding], most: int, helps: str = "**What helps:**") -> List[str]:
    """The problems as a list. When there are more than `most`, those with the
    same cause are one line: a trunk without its VLANs silences a hundred
    gateways, and must not hide the one stream that loses everything."""
    def told(f: Finding) -> str:
        return f"- {f.what} {helps} {' '.join(f.do)}"
    if len(found) <= most:
        return [told(f) for f in found]
    kinds: Dict[str, List[Finding]] = {}
    for f in found:         # the same but for names and numbers
        kinds.setdefault(re.sub(r"\S*\d\S*", "#", f.do[-1] if f.do else f.what), []).append(f)
    out = []
    for same in list(kinds.values())[:most]:
        others = [who for who in dict.fromkeys(f.who for f in same) if who and who != same[0].who]
        out.append(told(same[0]) + (f" The same problem on {_some(others, 8)}." if others else ""))
    rest = sum(map(len, list(kinds.values())[most:]))
    return out + ([f"- and {rest} more problem{'s' if rest != 1 else ''}"] if rest else [])


def _some(names: List[str], most: int = 12) -> str:
    return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


_SUBJECTS = (
    ("protocols", r"\b(bgp|ospf|is-?is|dhcp|vxlan|sessions?|neighbou?rs?|adjacenc\w+|protocols?)\b"),
    ("devices", r"\b(devices?|routers?|peers?)\b"),
    ("streams", r"\b(streams?|traffic|loss|lost|packets?|throughput)\b"),
    ("ports", r"\b(ports?|links?|interfaces?|cards?|nics?)\b"),
    ("problems", r"\b(problems?|wrong|issues?|errors?|fail\w*|broken|health\w*|why|(all|everything) (ok|fine|good|well)|"
                 r"status|state|fix|repair)\b"))
_ALL_OF_IT = re.compile(r"\b(summar\w+|overview)\b")


class Facts(NamedTuple):
    version: str
    devices: List[Row]
    streams: List[Row]
    ports: List[Row]

    def problems(self) -> List[Finding]:
        """Of everything that runs, the surest first"""
        found = [f for row in self.devices if _ours(row) and _running(row)
                 for f in of_device(row, self.devices, self.ports)]
        found += [f for s in self.streams if s.get("status") == "Running" for f in of_stream(s, self.ports)]
        once = {f.what: f for f in reversed(found)}         # two devices can have the same problem
        return sorted(reversed(once.values()), key=lambda f: -f.sure)

    def measured(self, question: str, about: Iterable[Row] = ()) -> str:
        """What answers the question without any model, as Markdown; "" when
        the question is not about the state of this server."""
        about, words, out = list(about), question.lower(), []
        for row in about:
            out.append(f"**{_name(row)}** " + line(row).partition(": ")[2])
            found = of_device(row, self.devices, self.ports, bgp_peers(str(row.get("device_id")), _name(row))
                              if _dict(row.get("bgp_config")) and _running(row) else {}) if _ours(row) else []
            out += [f"- {f.what} **What helps:** {' '.join(f.do)}" for f in found[:3]]
            if _ours(row) and not found:
                out.append("- netgen sees nothing wrong with it.")
        if about:
            return "\n".join(out)
        asked = [name for name, pattern in _SUBJECTS if re.search(pattern, words)]
        if _ALL_OF_IT.search(words) and not asked:
            asked = ["devices", "streams", "problems"]
        if "protocols" in asked or "devices" in asked:
            out += self._protocols([p for p in ("BGP", "OSPF", "IS-IS", "DHCP", "VXLAN")
                                    if p.lower().replace("-", "") in words.replace("-", "")])
        if "streams" in asked:
            out += self._streams()
        if "ports" in asked:
            up = [str(p.get("name")) for p in self.ports if p.get("operstate") == "up"]
            down = [str(p.get("name")) for p in self.ports if p.get("operstate") == "down"]
            out += [f"- Ports with a link: {_some(up) or 'none'}", f"- Ports without a link: {_some(down) or 'none'}",
                    f"- Used by devices or running streams: {_some(sorted(self._used())) or 'none'}"]
        if "problems" in asked or out:
            found = self.problems()
            if "problems" in asked and not found:
                out.append("- netgen sees no problem.")
            if "problems" in asked:
                out += lines(found, 4)
        return "\n".join(out)

    def _used(self) -> set:
        rows = [r for r in (*self.devices, *self.streams) if _running(r)]
        return {_place({"interface": r.get("interface")})[5:] for r in rows if r.get("interface")}

    def _protocols(self, wanted: List[str]) -> List[str]:
        if not self.devices:
            return ["- This server has no devices yet."]
        off, on = ([_name(d) for d in self.devices if _running(d) is up] for up in (False, True))
        out = [f"- Devices that run ({len(on)} of {len(self.devices)}): {_some(on) or 'none'}"]
        if off:
            out.append(f"- Devices that do not run: {_some(off)}")
        states: Dict[str, Dict[Any, List[str]]] = {}
        for d in filter(_running, self.devices):
            for name, up, _words in protocols(d):
                if not wanted or any(name.startswith(w) for w in wanted):
                    states.setdefault(name, {}).setdefault(up, []).append(_name(d))
        for name, by in sorted(states.items()):
            out.append(f"- {name}: " + "; ".join(
                f"**{word}** on {_some(by[up])}" for up, word in ((True, "up"), (False, "down"), (None, "not known"))
                if up in by))
        return out + [f"- {w} runs on none of the devices." for w in wanted if not any(n.startswith(w) for n in states)]

    def _streams(self) -> List[str]:
        if not self.streams:
            return ["- This server had no streams in the last 24 hours."]
        going = [s for s in self.streams if s.get("status") == "Running"]
        out = [f"- Streams that run ({len(going)} of {len(self.streams)}): "
               f"{_some([str(s.get('stream_name')) for s in going]) or 'none'}"]
        shares = [(s, lost(s)) for s in going or self.streams]
        when = "" if going else " (streams of the last 24 hours)"
        bad = [f"{s.get('stream_name')} **{p:.3g} %**" for s, p in shares if _really(s, p)]
        out.append(f"- With loss{when}: {_some(bad) or 'none'}")
        good = [str(s.get("stream_name")) for s, p in shares if p is not None and not _really(s, p)]
        if good:
            out.append(f"- Without loss: {_some(good)}")
        blind = [str(s.get("stream_name")) for s, p in shares if p is None]
        if blind:
            out.append(f"- Nobody counts what arrives of: {_some(blind)}")
        return out

    def text(self, about: Iterable[Row] = (), most: int = 25) -> str:
        """For the language model. about: devices of the question, first and
        with what is wrong. most: lines of each kind. What matters most is on
        top, as who asks may cut the end off."""
        about = list(about)
        out = [f"netgen server, version {self.version}"]
        found = [f for d in about if _ours(d) for f in of_device(d, self.devices, self.ports)] or self.problems()
        out.append("\nPROBLEMS THAT NETGEN SEES:" if found else "\nPROBLEMS THAT NETGEN SEES: none")
        out += lines(found, 6, "What helps:")
        by_state: Dict[Tuple[str, str], List[str]] = {}
        for d in self.devices:
            for name, up, _words in protocols(d) if _running(d) else ():
                word = "not known" if up is None else "UP" if up else "DOWN"
                by_state.setdefault((name, word), []).append(_name(d))
        shares = [(s, lost(s)) for s in self.streams]
        totals = [f"{name} is {word} on: {_some(names)}" for (name, word), names in sorted(by_state.items())]
        for words, names in (("Streams that lost packets", [
                f"{s.get('stream_name')} ({part:.3g} %)" for s, part in shares if _really(s, part)]),
                ("Streams without loss", [str(s.get("stream_name")) for s, part in shares
                                          if part is not None and not _really(s, part)])):
            if self.streams:
                totals.append(f"{words}: {_some(names) or 'none'}")
        out += ["", *totals] if totals else []
        used = {str(d.get("interface")) for d in self.devices} | {str(s.get("interface")) for s in self.streams}
        ports = [p for p in self.ports if p.get("operstate") == "up" or p.get("name") in used]
        ports.sort(key=lambda p: (p.get("name") not in used, str(p.get("name"))))
        out.append(f"\nPORTS ({len(self.ports)}, the ones that are up or in use):" if ports else "\nPORTS: none is up")
        out += [f"- {p.get('name')}: {p.get('operstate') or 'unknown'}" + (
            f", {p['speed'] // 1000}G" if (p.get("speed") or 0) >= 1000 else "") + f", MTU {p.get('mtu') or '?'}"
            for p in ports[:12]]
        rest = [d for d in self.devices if d not in about]
        rest.sort(key=lambda d: (all(up is not False for _n, up, _w in protocols(d)), _name(d)))
        run = sum(map(_running, self.devices))
        out.append(f"\nDEVICES ({len(self.devices)} in all, {run} running):" if self.devices else
                   "\nDEVICES: there are none yet")
        out += [f"- {line(d)}" for d in (about + rest)[:max(most, len(about))]]
        if len(about + rest) > most:
            out.append(f"- and {len(about + rest) - most} more")
        order = {"Running": 0}
        streams = sorted(self.streams, key=lambda s: str(s.get("updated_at") or ""), reverse=True)
        streams.sort(key=lambda s: order.get(str(s.get("status")), 1))
        going = sum(s.get("status") == "Running" for s in streams)
        out.append(f"\nSTREAMS ({len(streams)} in all, {going} running):" if streams else "\nSTREAMS: there are none yet")
        out += [f"- {stream_line(s)}" for s in streams[:max(8, going) if going < most else most]]
        return "\n".join(out)
