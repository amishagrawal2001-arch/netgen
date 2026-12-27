"""The ports of traffic streams, and what the stream of each port gets.

No window here: the table in Add Stream, Save and Paste all use it, so that
the table shows what is saved.

A port is "TG 0 - ens1f0", as in the server tree. Its streams are kept under
"TG 0 - Port: ens1f0", and a stored RX port looks like that as well.
"""
import copy
import re

from utils.pcap import settings_of

SAME = "Same as TX Port"
PAIRS = "Each other, in pairs"
NO_MAC = "00:00:00:00:00:00"
BROADCAST = "ff:ff:ff:ff:ff:ff"

_WITH_TG = re.compile(r"\s*TG\s*(\d+)\s*-\s*(.*)", re.IGNORECASE)
_COUNTING = ("Increment", "Decrement")


# ---------------------------------------------------------------- port names

def split_port(port):
    """("0", "ens1f0") of a port in any spelling, ("", "ens1f0") without a TG"""
    with_tg = _WITH_TG.fullmatch(str(port or ""))
    tg, name = (str(int(with_tg[1])), with_tg[2]) if with_tg else ("", str(port or ""))
    return tg, re.sub(r"^(?:Port:|[-•●\s])+", "", name).strip()


def port_of(key):
    """TG 0 - Port: ens1f0  gives  TG 0 - ens1f0"""
    tg, name = split_port(key)
    return f"TG {tg} - {name}" if tg else name


def stream_key(port):
    """TG 0 - ens1f0  gives  TG 0 - Port: ens1f0"""
    tg, name = split_port(port)
    return f"TG {tg} - Port: {name}" if tg else name


def same_port(one, other):
    """A port that is written without its server is on the one of the other."""
    (tg, name), (other_tg, other_name) = split_port(one), split_port(other)
    return name == other_name and (tg == other_tg or not tg or not other_tg)


def rx_of(stream, tx):
    """The RX port of a stream that is sent from `tx`, SAME for that port in
    any spelling."""
    rx = str(stream.get("rx_port") or
             (stream.get("protocol_selection") or {}).get("rx_port") or SAME).strip()
    if rx == SAME or same_port(rx, tx):
        return SAME
    tg, name = split_port(rx)
    return f"TG {tg or split_port(tx)[0]} - {name}"


def loss_of(tx, rx, wanted=True):
    """What the user reads about the loss of such a stream. A card does not
    get back what it sends."""
    if rx == SAME or same_port(rx, tx):
        return "not measured"
    return "measured" if wanted else "not measured"


def on_other_server(tx, rx):
    """Whether another server has the RX port"""
    return rx != SAME and split_port(rx)[0] != split_port(tx)[0]


def why_no_loss(tx, rx, stream=None):
    """Why the loss of such a stream can not be measured, "" when it can"""
    if stream and settings_of(stream):
        return "Loss is not measured: the packets of a PCAP file carry no number."
    if stream and (stream.get("engine") or (
            stream.get("protocol_selection") or {}).get("engine")) == "rdma":
        return "Loss is not measured: RDMA sends a test of its own."
    return ("Loss is not measured: the stream has no RX port. Choose one in Edit."
            if loss_of(tx, rx) == "not measured" else "")


def _wants_loss(stream):
    """Old sessions have it in protocol_selection only"""
    selection = stream.get("protocol_selection") or {}
    return bool(stream.get("flow_tracking_enabled") or selection.get("flow_tracking_enabled"))


def counted_elsewhere(stream, tx):
    """The RX port of a stream that another server has to count, or None"""
    rx = rx_of(stream, tx)
    return rx if on_other_server(tx, rx) and _wants_loss(stream) and not why_no_loss(
        tx, rx, stream) else None


def for_server(stream, tx, there=None):
    """The stream as its server gets it. Where no loss can be measured it must
    not count: it would report everything as lost. The stream itself keeps
    what the user chose. ``there``: how that server has the RX port of another
    one count the stream, see far_rx. An older server leaves it out."""
    rx = rx_of(stream, tx)
    if not on_other_server(tx, rx) and (rx != SAME or not _wants_loss(stream)):
        return stream
    sent = dict(stream, protocol_selection=dict(stream.get("protocol_selection") or {}))
    _store(sent, "rx_port", SAME)
    _store(sent, "flow_tracking_enabled", False)
    if there and counted_elsewhere(stream, tx):
        sent["rx_elsewhere"] = there
    return sent


# --------------------------------------------------------------- MAC addresses

def port_in(servers, port):
    """What the client knows about a port from the lists of its servers: MAC,
    MTU, speed ... {} when it is not there"""
    tg, name = split_port(port)
    return next((one for server in servers or () if str(server.get("tg_id", "0")) == tg
                 for one in server.get("interfaces") or ()
                 if isinstance(one, dict) and one.get("name") == name), {})


def mac_in(servers, port):
    """Its MAC, "" when nobody knows it"""
    mac = str(port_in(servers, port).get("mac_address") or "").strip().lower()
    return "" if mac == NO_MAC else mac


def _number(text, least=1):
    try:
        return max(least, int(text))
    except (TypeError, ValueError):
        return least


def first_mac(port_mac, mode="Fixed", count=1, step=1):
    """The MAC a stream starts with. One that counts gets made-up addresses of
    its own: the ports of one card have neighbouring MACs, so counting from
    the real one would send those of the next port."""
    if not port_mac or mode not in _COUNTING:
        return port_mac
    start = 1 if mode == "Increment" else 1 + (_number(count) - 1) * _number(step)
    return f"02:{port_mac[12:17]}:" + min(start, 0xffffff).to_bytes(3, "big").hex(":")


def macs_of(section, side):
    """The first and the last MAC of a stream, "" for the last with one only.
    `section` is its protocol_data["mac"], `side` "source" or "destination"."""
    first, mode = section.get(f"mac_{side}_address") or NO_MAC, section.get(f"mac_{side}_mode")
    count = _number(section.get(f"mac_{side}_count"))
    if mode not in _COUNTING or count == 1 or first == NO_MAC:
        return first, ""
    far = (count - 1) * _number(section.get(f"mac_{side}_step"))
    try:
        value = int(first.replace(":", ""), 16) + (far if mode == "Increment" else -far)
    except ValueError:
        return first, ""
    return first, (value % (1 << 48)).to_bytes(6, "big").hex(":")


def is_of_ports(section, side, ports, mac_of):
    """Is this the MAC of one of the ports, or none? Any other one, like that
    of a router, was chosen by the user."""
    mac = str(section.get(f"mac_{side}_address") or "").lower()
    how = [section.get(f"mac_{side}_{what}") for what in ("mode", "count", "step")]
    return mac in ("", NO_MAC) or any(
        mac in (mac_of(port), first_mac(mac_of(port), *how)) for port in ports if port != SAME)


def forget_port_macs(stream, tx, rx, mac_of):
    """For a stream that goes to another port: the MACs of the ports it had
    are left out, so that it gets those of its new ones."""
    section = (stream.get("protocol_data") or {}).get("mac")
    if isinstance(section, dict):
        for side in ("source", "destination"):
            if is_of_ports(section, side, (tx, rx), mac_of):
                section[f"mac_{side}_address"] = ""


# ----------------------------------------------------------------------- names

def name_of(stream):
    return (stream.get("protocol_selection") or {}).get("name") or stream.get("name") or ""


def names_on(streams, port, without=None):
    """The names in use on a port. `streams` is {key: [stream]}. `without`
    is a stream that does not count: the one that gets the name."""
    return {name_of(one) for key, on_it in streams.items() if same_port(key, port)
            for one in on_it if one is not without}


def free_names(name, count, taken):
    """The names of `count` new streams. "web" stays as it is for one stream
    while it is free, and gives web_1, web_2, ... for several. Without a name
    they are Stream_1, Stream_2, ... The names in `taken` are left out."""
    name = name.strip()
    if name and count == 1 and name not in taken:
        return [name]
    counted = re.fullmatch(r"(.+)_(\d{1,9})", name)
    base, number = (counted[1], int(counted[2])) if counted else (name or "Stream", 1)
    found = []
    while len(found) < count:
        if f"{base}_{number}" not in taken:
            found.append(f"{base}_{number}")
        number += 1
    return found


def free_name(name, taken):
    """`name`, with a number when it is in `taken`"""
    return free_names(name, 1, taken)[0]


# ----------------------------------------------------- one stream on each port

def partners(tx_ports):
    """({port: its partner}, "") for the first with the second port, the third
    with the fourth, on each server. Or ({}, what is wrong)."""
    on_server, found = {}, {}
    for port in tx_ports:
        on_server.setdefault(split_port(port)[0], []).append(port)
    for tg, ports in on_server.items():
        if len(ports) % 2:
            return {}, ("Pairs need an even number of ports on each server. "
                        f"TG {tg} has {len(ports)}.")
        for one, other in zip(ports[::2], ports[1::2]):
            found[one], found[other] = other, one
    return found, ""


def port_problem(tx_ports, rx, engine=""):
    """Why these ports do not go together, "" when they do"""
    if engine == "rdma" and len(tx_ports) > 1:
        return "RDMA sends from one port only."
    if rx == PAIRS:
        return partners(tx_ports)[1]
    if rx != SAME and any(same_port(rx, port) for port in tx_ports):
        return (f"{rx} is also a TX port. Choose another RX port or untick it."
                if len(tx_ports) > 1 else
                f"{rx} is also the TX port. Choose another RX port.")
    return ""


def _exchange(values):
    """Each value of the source is that of the destination, and back."""
    def other(key):
        there = key.replace("source", "destination")
        return there if there != key else key.replace("destination", "source")
    return {key: values.get(other(key), value) for key, value in values.items()}


def _turn_round(stream):
    """The way back: MAC and IP addresses and ports the other way round. What
    goes to all does that both ways."""
    data = stream.get("protocol_data") or {}
    for section in ("mac", "ipv4", "ipv6", "tcp", "udp", "rocev2"):
        if isinstance(data.get(section), dict) and str(
                data[section].get("mac_destination_address")).lower() != BROADCAST:
            data[section] = _exchange(data[section])
    if isinstance(stream.get("override_settings"), dict):
        stream["override_settings"] = _exchange(stream["override_settings"])


def _store(stream, key, value):
    """At the top, and in protocol_selection when it is there too."""
    stream[key] = value
    if key in (stream.get("protocol_selection") or {}):
        stream["protocol_selection"][key] = value


def streams_for_ports(details, tx_ports, rx, names, mac_of):
    """([(TX port, its stream)], "") or ([], what the user has to change).

    All ports get the stream `details`, except what belongs to the port: the
    name, the RX port, and the MAC addresses that are empty in `details`.
    `rx` is SAME, PAIRS or a port, `names` those in use on the ports, and
    mac_of(port) gives a MAC or "". The caller adds the stream_id.
    """
    problem = port_problem(tx_ports, rx, details.get("engine"))
    if problem:
        return [], problem
    partner, made = partners(tx_ports)[0] if rx == PAIRS else {}, []
    for port, name in zip(tx_ports, free_names(name_of(details), len(tx_ports), names)):
        stream = copy.deepcopy(details)
        for key in ("stream_id", "interface", "port"):      # those of another stream
            stream.pop(key, None)
            (stream.get("protocol_selection") or {}).pop(key, None)
        its_rx = partner.get(port, rx)
        if any(one == its_rx for one, _ in made):       # the second one of a pair
            _turn_round(stream)
        stream.setdefault("protocol_selection", {})["name"] = stream["name"] = name
        _store(stream, "rx_port", SAME if its_rx == SAME else stream_key(its_rx))
        _store(stream, "flow_tracking_enabled",
               loss_of(port, its_rx, _wants_loss(details)) == "measured")
        mac = (stream.get("protocol_data") or {}).get("mac")
        for side, its_port in (("source", port), ("destination", its_rx)):
            if isinstance(mac, dict) and not mac.get(f"mac_{side}_address"):
                mac[f"mac_{side}_address"] = first_mac(
                    "" if its_port == SAME else mac_of(its_port), mac.get(f"mac_{side}_mode"),
                    mac.get(f"mac_{side}_count"), mac.get(f"mac_{side}_step")) or NO_MAC
        made.append((port, stream))
    return made, ""
