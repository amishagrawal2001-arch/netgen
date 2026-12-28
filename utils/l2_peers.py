"""Which devices are at the other end of the server's ports.

The generators in `utils/l2_protocols.py` only send. This module listens:
it hears the LLDP, LACP, VRRP, IGMP, PIM and BFD frames that arrive on a
port and keeps one entry for each device that sent them.

Listening is passive. Nothing is sent, no address or port setting is
changed, and the kernel hands over only frames of these protocols (a
socket filter), so traffic tests on the same port are not slowed down.

  * `parse_frame()`   - bytes to a description of the sender (no I/O)
  * `PeerTable`       - what was heard, per port, with its time to live
  * `PeerFinder`      - the listening thread, one socket per port
  * `describe()`      - peers, ports and which session belongs to which
                        peer, as GET /api/l2/peers returns it

What a port can not show: LLDP frames that the network card's own LLDP
agent keeps for itself (some Intel and Broadcom cards), and IGMP joins of
versions 1 and 2, which go to the group's own address and which a card
drops unless something on the server joined that group.
"""

from __future__ import annotations

import ctypes
import ipaddress
import logging
import os
import re
import selectors
import socket
import struct
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

PROTOCOLS = ("lldp", "lacp", "vrrp", "igmp", "pim", "bfd")

# Seconds without a frame after which a peer counts as lost, for protocols
# whose frames do not say it themselves.
_LACP_LIFE_S = 95.0     # three slow periods (30 s) and some air
_IGMP_LIFE_S = 260.0    # RFC 3376 group membership interval
_MAX_LIFE_S = 3600.0
# A lost peer stays in the list this long, so that one can see it left.
_LOST_KEEP_S = 120.0
# The other router took over the asking when a querier is silent this long.
_QUERIER_S = 255.0
# Per port and protocol, so that many peers of one protocol never keep the
# device on the cable out. More than the sessions that can run on a port.
_MAX_PEERS = 512
_MAX_GROUPS_PER_PEER = 64
_MAX_SOURCES = 64


# ------------------------------------------------------------------ parsing


def _mac(raw: bytes) -> str:
    return ":".join(f"{b:02x}" for b in raw)


def _text(raw: bytes, limit: int = 160) -> str:
    """Text a device sent about itself: one printable line."""
    s = raw.decode("utf-8", errors="replace")
    s = "".join(c if c.isprintable() else " " for c in s)
    return " ".join(s.split())[:limit]


def _net_address(raw: bytes) -> str:
    """An LLDP network address: one byte for the family, then the address."""
    if len(raw) == 5 and raw[0] == 1:
        return str(ipaddress.IPv4Address(raw[1:]))
    if len(raw) == 17 and raw[0] == 2:
        return str(ipaddress.IPv6Address(raw[1:]))
    return raw.hex(":")


_LLDP_CAPS = ((0x04, "switch"), (0x10, "router"), (0x08, "access point"),
              (0x20, "phone"), (0x80, "station"))
_DIGITS_OR_MAC = re.compile(r"^(\d+|([0-9a-f]{2}[:-]){5}[0-9a-f]{2})$", re.I)


def port_label(port_id: str, port_descr: str) -> str:
    """The name of a peer's port that a person knows it by. Some devices
    send an index ("651") or a MAC as the ID and the name as description."""
    port_id, port_descr = (port_id or "").strip(), (port_descr or "").strip()
    if port_descr and (not port_id or _DIGITS_OR_MAC.match(port_id)):
        return port_descr
    return port_id


def _parse_lldp(p: bytes) -> Optional[Dict[str, Any]]:
    info: Dict[str, Any] = {"mgmt_ips": []}
    ttl = None
    at = 0
    while at + 2 <= len(p):
        head = struct.unpack_from("!H", p, at)[0]
        kind, size = head >> 9, head & 0x1FF
        v = p[at + 2:at + 2 + size]
        at += 2 + size
        if len(v) < size or kind == 0:
            break
        if kind == 1 and size > 1:
            info["chassis_id"] = (
                _mac(v[1:]) if v[0] == 4 and size == 7
                else _net_address(v[1:]) if v[0] == 5 else _text(v[1:]))
        elif kind == 2 and size > 1:
            info["port_id"] = (
                _mac(v[1:]) if v[0] == 3 and size == 7
                else _net_address(v[1:]) if v[0] == 4 else _text(v[1:]))
        elif kind == 3 and size >= 2:
            ttl = struct.unpack_from("!H", v)[0]
        elif kind == 4:
            info["port_descr"] = _text(v)
        elif kind == 5:
            info["sys_name"] = _text(v)
        elif kind == 6:
            info["sys_descr"] = _text(v, 240)
        elif kind == 7 and size >= 4:
            on = struct.unpack_from("!H", v, 2)[0]
            info["capabilities"] = [n for bit, n in _LLDP_CAPS if on & bit]
        elif kind == 8 and size > 1 and 1 < v[0] < size:
            if v[1] in (1, 2) and len(info["mgmt_ips"]) < 4:
                info["mgmt_ips"].append(_net_address(v[1:1 + v[0]]))
    if ttl is None or not info.get("chassis_id") or not info.get("port_id"):
        return None
    return {
        "protocol": "lldp",
        "key": f"{info['chassis_id']}/{info['port_id']}",
        "name": info.get("sys_name") or info["chassis_id"],
        "port": port_label(info["port_id"], info.get("port_descr", "")),
        "address": (info["mgmt_ips"] or [""])[0],
        "life_s": float(ttl), "left": ttl == 0, "info": info,
    }


def _parse_lacp(p: bytes) -> Optional[Dict[str, Any]]:
    if len(p) < 42 or p[0] != 1 or p[2] != 1 or p[22] != 2:
        return None         # not a LACPDU with an actor and a partner

    def side(at):
        prio, system, key, port_prio, port, state = struct.unpack_from(
            "!H6sHHHB", p, at)
        return {"system_priority": prio, "system": _mac(system), "key": key,
                "port_priority": port_prio, "port": port, "state": state}
    actor, partner = side(4), side(24)
    return {
        "protocol": "lacp", "key": f"{actor['system']}/{actor['port']}",
        "name": actor["system"], "port": str(actor["port"]), "address": "",
        "life_s": _LACP_LIFE_S, "info": {"actor": actor, "partner": partner},
    }


def _parse_vrrp(p: bytes, src: str) -> Optional[Dict[str, Any]]:
    if len(p) < 8 or p[0] & 0x0F != 1 or p[0] >> 4 not in (2, 3):
        return None
    version, vrid, prio, count = p[0] >> 4, p[1], p[2], p[3]
    v6 = ":" in src
    every = float(p[5]) if version == 2 else (
        (struct.unpack_from("!H", p, 4)[0] & 0x0FFF) / 100.0)
    size, vips = (16 if v6 else 4), []
    for i in range(min(count, 16)):
        a = p[8 + i * size:8 + (i + 1) * size]
        if len(a) == size:
            vips.append(str(ipaddress.ip_address(a)))
    return {
        "protocol": "vrrp", "key": f"{vrid}/{src}",
        "name": src, "port": "", "address": src,
        # Backups take over after three intervals and a skew.
        "life_s": max(4.0, 3.6 * every), "left": prio == 0,
        "info": {"version": version, "vrid": vrid, "priority": prio,
                 "virtual_ips": vips, "interval_s": every},
    }


_ONLY, _ALL_BUT, _MORE, _LESS = 1, 2, 5, 6      # record types (RFC 3376)


def _parse_igmp(p: bytes, src: str) -> Optional[Dict[str, Any]]:
    if len(p) < 8:
        return None
    kind = p[0]
    group = str(ipaddress.IPv4Address(p[4:8]))
    # (record type of version 3, group, sources). A join of versions 1 and 2
    # is "all sources", a leave "from no source".
    reports: List[Tuple[int, str, List[str]]] = []
    if kind in (0x12, 0x16):
        reports.append((_ALL_BUT, group, []))
    elif kind == 0x17:
        reports.append((_ONLY, group, []))
    elif kind == 0x22:
        at = 8
        for _ in range(min(struct.unpack_from("!H", p, 6)[0], 128)):
            if at + 8 > len(p):
                break
            mode, aux, count = p[at], p[at + 1], struct.unpack_from(
                "!H", p, at + 2)[0]
            end = at + 8 + count * 4
            if end > len(p):
                break
            # "Is from these" (1) may name only the sources that a router
            # asked about: an addition. Without any, the host has left.
            reports.append((
                {1: _MORE if count else _ONLY, 3: _ONLY,
                 4: _ALL_BUT}.get(mode, mode),
                str(ipaddress.IPv4Address(p[at + 4:at + 8])),
                [str(ipaddress.IPv4Address(p[i:i + 4]))
                 for i in range(at + 8, end, 4)]))
            at = end + aux * 4
    elif kind != 0x11:
        return None
    version = {0x12: 1, 0x16: 2, 0x17: 2, 0x22: 3}.get(kind) or (
        3 if len(p) >= 12 else 2 if p[1] else 1)
    return {
        "protocol": "igmp", "key": src, "name": src, "port": "",
        "address": src, "life_s": _IGMP_LIFE_S,
        "reports": reports,
        "info": {"version": version, "querier": kind == 0x11},
    }


def _parse_pim(p: bytes, src: str) -> Optional[Dict[str, Any]]:
    if len(p) < 4 or p[0] != 0x20:      # version 2, Hello
        return None
    info: Dict[str, Any] = {"hold_time": 105, "dr_priority": None,
                            "generation_id": None}
    at = 4
    while at + 4 <= len(p):
        kind, size = struct.unpack_from("!HH", p, at)
        v = p[at + 4:at + 4 + size]
        at += 4 + size
        if len(v) < size:
            break
        if kind == 1 and size == 2:
            info["hold_time"] = struct.unpack("!H", v)[0]
        elif kind == 19 and size == 4:
            info["dr_priority"] = struct.unpack("!I", v)[0]
        elif kind == 20 and size == 4:
            info["generation_id"] = struct.unpack("!I", v)[0]
    hold = info["hold_time"]
    return {
        "protocol": "pim", "key": src, "name": src, "port": "",
        "address": src, "left": hold == 0, "info": info,
        "life_s": _MAX_LIFE_S if hold == 0xFFFF else float(hold),
    }


BFD_STATES = ("AdminDown", "Down", "Init", "Up")
BFD_DIAGS = ("", "control detection time expired", "echo function failed",
             "neighbor signaled session down", "forwarding plane reset",
             "path down", "concatenated path down",
             "administratively down", "reverse concatenated path down")


def _parse_bfd(p: bytes, src: str) -> Optional[Dict[str, Any]]:
    if len(p) < 24 or p[0] >> 5 != 1:
        return None
    mine, yours, tx, rx = struct.unpack_from("!IIII", p, 4)
    if not mine:
        return None                     # RFC 5880 6.8.6: to be discarded
    diag = p[0] & 0x1F
    return {
        "protocol": "bfd", "key": f"{src}/{mine:08x}", "name": src,
        "port": "", "address": src,
        "life_s": max(4.0, 1.2 * p[2] * max(tx / 1e6, 1.0)),
        "info": {"state": BFD_STATES[p[1] >> 6], "detect_mult": p[2],
                 "diag": BFD_DIAGS[diag] if diag < len(BFD_DIAGS) else str(diag),
                 "discriminator": mine, "your_discriminator": yours,
                 "tx_us": tx, "rx_us": rx, "poll": bool(p[1] & 0x20)},
    }


def _parse_ip(kind: int, p: bytes) -> Optional[Dict[str, Any]]:
    if kind == 0x0800:
        if len(p) < 20 or p[0] >> 4 != 4:
            return None
        head, total = (p[0] & 0x0F) * 4, struct.unpack_from("!H", p, 2)[0]
        if head < 20 or struct.unpack_from("!H", p, 6)[0] & 0x1FFF:
            return None                 # a later fragment has no header
        proto, src = p[9], str(ipaddress.IPv4Address(p[12:16]))
        body = p[head:total] if total >= head else p[head:]
    else:
        if len(p) < 40 or p[0] >> 4 != 6:
            return None
        proto, src = p[6], str(ipaddress.IPv6Address(p[8:24]))
        body = p[40:40 + struct.unpack_from("!H", p, 4)[0]]
    if proto == 112:
        return _parse_vrrp(body, src)
    if proto == 103:
        return _parse_pim(body, src)
    if proto == 2 and kind == 0x0800:
        return _parse_igmp(body, src)
    if proto == 17 and len(body) > 8 and struct.unpack_from(
            "!H", body, 2)[0] in (3784, 4784):
        peer = _parse_bfd(body[8:], src)
        if peer is not None:
            peer["to"] = str(ipaddress.ip_address(p[16:20] if kind == 0x0800 else p[24:40]))
        return peer
    return None


_TAGS = (0x8100, 0x88A8, 0x9100)


def parse_frame(raw: bytes, tags: Iterable[int] = ()) -> Optional[Dict[str, Any]]:
    """The sender of a frame, or None when it is not one of our protocols.

    `tags`: VLAN IDs that the kernel took off the frame already, outermost
    first. Never raises: the bytes come from the wire.
    """
    try:
        vlans = [int(t) for t in tags]
        kind, at = struct.unpack_from("!H", raw, 12)[0], 14
        while kind in _TAGS and len(vlans) < 4:
            tci, kind = struct.unpack_from("!HH", raw, at)
            vlans.append(tci & 0x0FFF)
            at += 4
        body = raw[at:]
        if kind == 0x88CC:
            peer = _parse_lldp(body)
        elif kind == 0x8809:
            peer = _parse_lacp(body)
        elif kind in (0x0800, 0x86DD):
            peer = _parse_ip(kind, body)
        else:
            return None
    except (struct.error, IndexError, ValueError):
        return None
    if peer is None:
        return None
    vlans = [v for v in vlans if v]     # VLAN 0 is a priority, not a VLAN
    peer["mac"] = _mac(raw[6:12])
    peer["vlan"] = vlans[-1] if vlans else None
    peer["outer_vlan"] = vlans[-2] if len(vlans) > 1 else None
    if vlans:
        peer["key"] += f"@{'.'.join(map(str, vlans))}"
    return peer


# -------------------------------------------------------------- what was heard


def follow_key(iface: str, protocol: str, peer: Any = None, us: Any = None,
               vlan: Any = None, outer_vlan: Any = None) -> tuple:
    """Which peer an emulation answers: with LACP the device on the cable, with
    BFD the one with this address that talks to ours."""
    if protocol == "lacp":
        return iface, protocol
    return iface, protocol, str(peer), str(us), _vlan(vlan), _vlan(outer_vlan)


class PeerTable:
    """Peers per port. Safe to use from several threads."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._ports: Dict[str, Dict[str, Dict[str, Any]]] = {}
        # {(port, protocol): when} for the full ones: nobody is lost before.
        self._full: Dict[Tuple[str, str], float] = {}
        # {follow_key(): [who answers this peer]}
        self._followers: Dict[tuple, List[Callable[[Dict[str, Any]], Any]]] = {}

    def follow(self, key: tuple, call: Callable[[Dict[str, Any]], Any]) -> Callable[[], None]:
        """Hand each frame of this peer to `call`, in the listening thread.
        Returns what ends that."""
        with self._lock:
            self._followers.setdefault(key, []).append(call)

        def end():
            with self._lock:
                calls = self._followers.get(key, [])
                if call in calls:
                    calls.remove(call)
                if not calls:
                    self._followers.pop(key, None)
        return end

    def heard(self, iface: str, peer: Dict[str, Any]) -> None:
        if peer["protocol"] in ("lacp", "bfd"):
            with self._lock:
                calls = list(self._followers.get(follow_key(
                    iface, peer["protocol"], peer.get("address"), peer.get("to"),
                    peer.get("vlan"), peer.get("outer_vlan")), ()))
            for call in calls:
                try:
                    call(peer)
                except Exception:
                    logger.exception("[L2 PEERS] an answer failed")
        now = self._clock()
        with self._lock:
            here = self._ports.setdefault(iface, {})
            key = f"{peer['protocol']}|{peer['key']}"
            rec = here.get(key)
            if peer.get("left") and rec is None:
                return              # it says goodbye before we knew it
            full = iface, peer["protocol"]
            if rec is None:
                if not self._make_room(full, here, now):
                    return
                rec = here[key] = {"id": f"{iface}|{key}", "iface": iface,
                                   "first": now, "frames": 0, "groups": {},
                                   "asked": None}
            life = min(max(float(peer.get("life_s") or 0), 0.0), _MAX_LIFE_S)
            rec["last"] = now
            rec["until"] = now if peer.get("left") else now + life
            if rec["until"] < self._full.get(full, 0.0):
                del self._full[full]
            rec["frames"] += 1
            rec["left"] = bool(peer.get("left"))
            if rec["left"] and peer["protocol"] == "lldp":
                return              # a goodbye has no names: keep the known
            info = dict(peer.get("info") or {})
            if peer["protocol"] == "igmp":
                self._groups(rec["groups"], peer.get("reports") or (), now)
                if info.get("querier"):
                    rec["asked"] = now
            for k in ("protocol", "name", "port", "address", "mac", "vlan",
                      "outer_vlan"):
                rec[k] = peer.get(k)
            rec["info"] = info

    @staticmethod
    def _groups(groups: Dict[str, Tuple[float, Optional[set]]],
                reports: Iterable[Tuple[int, str, List[str]]],
                now: float) -> None:
        """Keep the groups of a host: {group: (when, sources or None)}.
        None: from everywhere, or from more sources than are kept."""
        for g in [g for g, (at, _) in groups.items()
                  if now - at > _IGMP_LIFE_S]:
            del groups[g]
        for kind, g, sources in reports:
            known = g in groups
            have = groups[g][1] if known else set()
            if kind == _ONLY:
                have = set(sources)
            elif kind == _ALL_BUT:
                have = None
            elif kind == _MORE:
                have = None if have is None else have | set(sources)
            elif kind == _LESS:
                if not known:
                    continue
                have = None if have is None else have - set(sources)
            else:
                continue
            if have is not None and not have:
                groups.pop(g, None)     # from no source: it left the group
            elif known or len(groups) < _MAX_GROUPS_PER_PEER:
                if have is not None and len(have) > _MAX_SOURCES:
                    have = None
                groups[g] = (now, have)

    def _make_room(self, full: Tuple[str, str],
                   here: Dict[str, Dict[str, Any]], now: float) -> bool:
        """Whether one more peer fits. The one that is lost longest goes for
        it: a BFD peer that restarted comes back as another one. Quick for a
        flood of made-up peers on a port that is full."""
        if now <= self._full.get(full, now - 1):
            return False
        self._full.pop(full, None)
        mine = [(r["until"], k) for k, r in here.items()
                if r["protocol"] == full[1]]
        if len(mine) < _MAX_PEERS:
            return True
        until, key = min(mine)
        if now > until or here[key]["left"]:
            del here[key]
            return True
        self._full[full] = until
        return False

    def _forget(self, here: Dict[str, Dict[str, Any]], now: float) -> None:
        for key in [k for k, r in here.items()
                    if now > r["until"] + _LOST_KEEP_S]:
            del here[key]

    def peers(self) -> List[Dict[str, Any]]:
        now = self._clock()
        out = []
        with self._lock:
            for here in self._ports.values():
                self._forget(here, now)
                for r in here.values():
                    p = {k: r[k] for k in (
                        "id", "iface", "protocol", "name", "port", "address",
                        "mac", "vlan", "outer_vlan", "frames", "left")}
                    p["info"] = dict(r["info"])
                    if r["protocol"] == "igmp":
                        p["info"]["groups"] = sorted(
                            g for g, (at, _) in r["groups"].items()
                            if now - at <= _IGMP_LIFE_S)
                        p["info"]["querier"] = (
                            r["asked"] is not None
                            and now - r["asked"] <= _QUERIER_S)
                    p["known_s"] = round(now - r["first"], 1)
                    p["age_s"] = round(now - r["last"], 1)
                    p["lost"] = now > r["until"] or r["left"]
                    p["source"] = "heard"
                    out.append(p)
        return out

    def drop_port(self, iface: str) -> None:
        with self._lock:
            self._ports.pop(iface, None)
            for full in [f for f in self._full if f[0] == iface]:
                del self._full[full]


# ----------------------------------------------------------------- the filter
#
# A classic BPF program, so that the kernel passes on our protocols only.
# It is written with labels and assembled here: the server may have no
# libpcap, and scapy's compiler needs one.

_LDH, _LDB, _LDXB = 0x28, 0x30, 0xB1        # absolute loads; X = 4*(byte & 15)
_LDW = 0x20
_LDH_X = 0x48                               # load a half word at X + k
_JEQ, _JSET, _RET = 0x15, 0x45, 0x06
_AD_PKTTYPE = 0xFFFFF000 + 4                # SKF_AD_OFF + SKF_AD_PKTTYPE
_PACKET_OUTGOING = 4


def _filter_program() -> List[Tuple[int, int, int, int]]:
    """[(code, jump if true, jump if false, value)]"""
    prog: List[Tuple[Any, ...]] = []        # with labels in place of jumps
    where: Dict[str, int] = {}

    def op(code, k, yes=None, no=None):
        prog.append((code, yes, no, k))

    def label(name):
        where[name] = len(prog)

    op(_LDW, _AD_PKTTYPE)                   # not what this server sends
    op(_JEQ, _PACKET_OUTGOING, "drop")
    for depth in range(3):                  # untagged, one tag, two tags
        at = 12 + 4 * depth
        label(f"type{depth}")
        op(_LDH, at)
        op(_JEQ, 0x8809, "take")
        op(_JEQ, 0x88CC, "take")
        op(_JEQ, 0x0800, f"four{depth}")
        op(_JEQ, 0x86DD, f"six{depth}")
        if depth < 2:
            for tag in _TAGS[:-1]:
                op(_JEQ, tag, f"type{depth + 1}")
            op(_JEQ, _TAGS[-1], f"type{depth + 1}", "drop")
        else:
            op(_RET, 0)
        ip = at + 2
        label(f"four{depth}")
        op(_LDB, ip + 9)
        for proto in (2, 103, 112):
            op(_JEQ, proto, "take")
        op(_JEQ, 17, None, "drop")
        op(_LDH, ip + 6)
        op(_JSET, 0x1FFF, "drop")           # a later fragment
        op(_LDXB, ip)
        op(_LDH_X, ip + 2)
        op(_JEQ, 3784, "take")
        op(_JEQ, 4784, "take", "drop")
        label(f"six{depth}")
        op(_LDB, ip + 6)
        for proto in (103, 112):
            op(_JEQ, proto, "take")
        op(_JEQ, 17, None, "drop")
        op(_LDH, ip + 42)
        op(_JEQ, 3784, "take")
        op(_JEQ, 4784, "take", "drop")
    label("take")
    op(_RET, 0x40000)
    label("drop")
    op(_RET, 0)

    out = []
    for i, (code, yes, no, k) in enumerate(prog):
        jt = where[yes] - i - 1 if yes else 0
        jf = where[no] - i - 1 if no else 0
        assert 0 <= jt < 256 and 0 <= jf < 256
        out.append((code, jt, jf, k & 0xFFFFFFFF))
    return out


# ---------------------------------------------------------------- the sockets

_SOL_PACKET = 263
_PACKET_ADD_MEMBERSHIP = 1
_PACKET_MR_MULTICAST = 0
_PACKET_AUXDATA = 8
_PACKET_IGNORE_OUTGOING = 23        # Linux 4.20
_SO_ATTACH_FILTER = 26
_ETH_P_ALL = 0x0003
_AUX_VLAN_VALID = 0x10

# Where the protocols send to. A card passes a multicast frame on only when
# somebody asked for its address.
_GROUPS = (
    "01:80:c2:00:00:02",                                            # LACP
    "01:80:c2:00:00:0e", "01:80:c2:00:00:03", "01:80:c2:00:00:00",  # LLDP
    "01:00:5e:00:00:12", "33:33:00:00:00:12",                       # VRRP
    "01:00:5e:00:00:0d", "33:33:00:00:00:0d",                       # PIM
    "01:00:5e:00:00:01", "01:00:5e:00:00:02", "01:00:5e:00:00:16",  # IGMP
)


def _open_socket(iface: str) -> socket.socket:
    """A socket that hears our protocols on `iface`. Raises OSError."""
    index = socket.if_nametoindex(iface)
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, 0)
    try:
        # Everything is set before the bind: until then nothing arrives.
        prog = _filter_program()
        code = b"".join(struct.pack("HBBI", *i) for i in prog)
        buf = ctypes.create_string_buffer(code, len(code))
        s.setsockopt(socket.SOL_SOCKET, _SO_ATTACH_FILTER,
                     struct.pack("HP", len(prog), ctypes.addressof(buf)))
        s.setsockopt(_SOL_PACKET, _PACKET_AUXDATA, 1)
        try:
            # Without this the kernel copies every frame the server sends
            # before the filter drops it.
            s.setsockopt(_SOL_PACKET, _PACKET_IGNORE_OUTGOING, 1)
        except OSError:
            pass
        for group in _GROUPS:
            addr = bytes.fromhex(group.replace(":", ""))
            try:
                s.setsockopt(_SOL_PACKET, _PACKET_ADD_MEMBERSHIP, struct.pack(
                    "iHH8s", index, _PACKET_MR_MULTICAST, 6, addr))
            except OSError as exc:
                logger.debug(f"[L2 PEERS] {iface}: no {group}: {exc}")
        s.setblocking(False)
        s.bind((iface, _ETH_P_ALL))
    except BaseException:
        s.close()
        raise
    return s


def _taken_tag(ancillary) -> List[int]:
    """The VLAN tag that the card or kernel took off the frame."""
    for level, kind, data in ancillary:
        if level == _SOL_PACKET and kind == _PACKET_AUXDATA and len(data) >= 20:
            status = struct.unpack_from("I", data)[0]
            tci = struct.unpack_from("H", data, 16)[0]
            if status & _AUX_VLAN_VALID or tci:
                return [tci & 0x0FFF]
    return []


class PeerFinder:
    """Listens on the wanted ports in one thread.

    A port is wanted for a while after somebody asked for its peers
    (`watch`), and for as long as an emulation runs on it. The thread ends
    by itself when no port is wanted any more.
    """

    HOLD_S = 600.0          # a hidden tab does not ask; LLDP comes every 30 s
    TICK_S = 1.0
    RETRY_S = 5.0
    # Frames of one port that are read in one tick. A traffic test may send
    # these protocols at line rate, and this thread must not eat the server.
    # 500 BFD peers send 600 a second.
    PER_TICK = 2000

    def __init__(self, session_ports: Callable[[], Iterable[str]] = lambda: (),
                 table: Optional[PeerTable] = None,
                 open_socket: Callable[[str], Any] = _open_socket,
                 port_index: Callable[[str], int] = socket.if_nametoindex,
                 clock: Callable[[], float] = time.monotonic):
        self.table = table or PeerTable(clock)
        self._session_ports = session_ports
        self._open_socket = open_socket
        self._port_index = port_index
        self._clock = clock
        self._lock = threading.Lock()
        self._wanted: Dict[str, float] = {}
        self._state: Dict[str, Dict[str, Any]] = {}
        self._thread: Optional[threading.Thread] = None

    def watch(self, ports: Iterable[str], hold_s: Optional[float] = None) -> None:
        until = self._clock() + (self.HOLD_S if hold_s is None else hold_s)
        with self._lock:
            for p in ports:
                self._wanted[p] = max(until, self._wanted.get(p, 0.0))
            if self._wanted and (self._thread is None
                                 or not self._thread.is_alive()):
                self._thread = threading.Thread(
                    target=self._run, daemon=True, name="l2-peers")
                self._thread.start()

    def state(self) -> Dict[str, Dict[str, Any]]:
        """{port: {"listening": bool, "busy": bool, "error": str}}"""
        with self._lock:
            return {p: dict(s) for p, s in self._state.items()}

    # ------------------------------------------------------------- the thread
    def _run(self) -> None:
        sel = selectors.DefaultSelector()
        open_: Dict[str, Dict[str, Any]] = {}
        try:
            tick = 0.0
            while True:
                now = self._clock()
                if now >= tick:
                    tick = now + self.TICK_S
                    if not self._tick(sel, open_, now):
                        return
                for key, _ in sel.select(max(0.0, tick - self._clock())):
                    self._read(sel, key.data)
        except Exception:
            logger.exception("[L2 PEERS] the listener stopped")
        finally:
            for port in open_.values():
                self._close(sel, port)
            sel.close()
            with self._lock:
                if self._thread is threading.current_thread():
                    self._state.clear()
                    self._thread = None

    def _tick(self, sel, open_, now: float) -> bool:
        """Open and close sockets. False when there is nothing left to do."""
        try:
            busy = set(self._session_ports())
        except Exception as exc:
            logger.debug(f"[L2 PEERS] sessions not known: {exc}")
            busy = set()
        with self._lock:
            self._wanted = {p: t for p, t in self._wanted.items() if t > now}
            wanted = set(self._wanted) | busy
            if not wanted:
                # Under the lock: a watch() from now on starts a new thread.
                # What was heard goes too: nobody listens any more, so it
                # would look lost later.
                for name in open_:
                    self.table.drop_port(name)
                self._state.clear()
                self._thread = None
                return False
        for name in [n for n in open_ if n not in wanted]:
            self._close(sel, open_.pop(name))
            self.table.drop_port(name)
            self._set(name, None)
        for name in wanted:
            try:
                index = self._port_index(name)
            except (OSError, TypeError, ValueError):
                index = None        # one odd name must not end the listener
            port = open_.get(name)
            if port and port["index"] != index:
                # Removed, or made again under the same name.
                self._close(sel, open_.pop(name))
                self.table.drop_port(name)
                port = None
            if port is None:
                port = self._open(name, index, now)
                if port is None:
                    continue
                open_[name] = port
            if not port["polled"]:
                sel.register(port["sock"], selectors.EVENT_READ, port)
                port["polled"] = True
            self._set(name, {"listening": True, "error": "",
                             "busy": port["read"] >= self.PER_TICK})
            port["read"] = 0
        return True

    def _open(self, name: str, index: Optional[int], now: float):
        with self._lock:
            before = self._state.get(name) or {}
        if index is not None and now < before.get("retry_at", 0.0):
            return None
        retry_at = 0.0
        if index is None:
            error = "This server has no such port."     # until it is back
        else:
            retry_at = now + self.RETRY_S
            try:
                return {"name": name, "index": index, "read": 0,
                        "polled": False, "sock": self._open_socket(name)}
            except PermissionError:
                error = "The server may not listen: it needs root or CAP_NET_RAW."
            except OSError as exc:
                error = f"Can not listen: {exc.strerror or exc}"
        if error != before.get("error"):
            logger.warning(f"[L2 PEERS] {name}: {error}")
        self._set(name, {"listening": False, "busy": False, "error": error,
                         "retry_at": retry_at})
        return None

    def _set(self, name: str, state: Optional[Dict[str, Any]]) -> None:
        with self._lock:
            if state is None:
                self._state.pop(name, None)
            else:
                self._state[name] = state

    @staticmethod
    def _close(sel, port) -> None:
        if port["polled"]:
            try:
                sel.unregister(port["sock"])
            except (KeyError, ValueError, OSError):
                pass
        port["sock"].close()

    def _read(self, sel, port) -> None:
        for _ in range(64):
            if port["read"] >= self.PER_TICK:
                # Enough for now; the kernel drops what does not fit.
                sel.unregister(port["sock"])
                port["polled"] = False
                return
            try:
                raw, extra, _flags, addr = port["sock"].recvmsg(2048, 256)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                return                  # the port went down; it comes back
            port["read"] += 1
            if len(addr) > 2 and addr[2] == _PACKET_OUTGOING:
                continue
            peer = parse_frame(raw, _taken_tag(extra))
            if peer is not None:
                self.table.heard(port["name"], peer)


# ------------------------------------------------------------------- the ports

_SYS_NET = "/sys/class/net"


def _sys(iface: str, name: str) -> str:
    try:
        with open(f"{_SYS_NET}/{iface}/{name}") as f:
            return f.read().strip()
    except (OSError, ValueError):
        return ""


def network_cards() -> List[str]:
    """The server's real Ethernet ports: no bridges, VLANs, tunnels or the
    ports of containers, on which the same frames would be heard again."""
    try:
        names = sorted(os.listdir(_SYS_NET))
    except OSError:
        return []
    return [n for n in names if _sys(n, "type") == "1"
            and os.path.exists(f"{_SYS_NET}/{n}/device")]


def port_facts(names: Iterable[str],
               protected: Optional[Dict[str, str]] = None
               ) -> List[Dict[str, Any]]:
    """`protected`: {port: why} for the ports that carry the connection to
    the server itself, with the cards beneath a bond, bridge or VLAN."""
    out = []
    for n in names:
        speed = _sys(n, "speed")
        why = (protected or {}).get(n)
        out.append({
            "iface": n,
            "up": _sys(n, "operstate") in ("up", "unknown"),
            "speed_mbps": int(speed) if speed.isdigit() else 0,
            "mac": _sys(n, "address").lower(),
            "card": os.path.exists(f"{_SYS_NET}/{n}/device"),
            "management": why is not None,
            "management_why": why or "",
        })
    return out


# ---------------------------------------------------------------- the answer


def _from_lldp_service(neighbors: Dict[str, List[Dict[str, Any]]],
                       cards: Iterable[str] = ()) -> List[Dict[str, Any]]:
    """What the server's own LLDP service (lldpd) knows already. LLDP comes
    every 30 seconds; this shows the switches without that wait. The service
    also hears itself through the tunnel of a device (veth5010 and
    veth5010-peer); only on two `cards` is that a cable."""
    out, us = [], socket.gethostname().split(".")[0].lower()
    for iface, found in (neighbors or {}).items():
        for n in found:
            chassis, port = n.get("chassis_id") or "", n.get("port_id") or ""
            name = str(n.get("sys_name") or "")
            if not (chassis or name) or (
                    iface not in cards and name.split(".")[0].lower() == us):
                continue
            via = str(n.get("via") or "LLDP").lower()
            proto = "lldp" if via.startswith("lldp") else (
                "cdp" if via.startswith("cdp") else via)
            ips = list(n.get("mgmt_ips") or [])
            out.append({
                "id": f"{iface}|{proto}|{chassis}/{port}", "iface": iface,
                "protocol": proto, "name": n.get("sys_name") or chassis,
                "port": port_label(port, n.get("port_descr") or ""),
                "address": ips[0] if ips else "", "mac": "",
                "vlan": None, "outer_vlan": None, "frames": None,
                "left": False, "lost": False, "known_s": None, "age_s": None,
                "source": "lldpd",
                "info": {"chassis_id": chassis, "port_id": port,
                         "port_descr": n.get("port_descr") or "",
                         "sys_name": n.get("sys_name") or "",
                         "sys_descr": n.get("sys_descr") or "",
                         "mgmt_ips": ips},
            })
    return out


def peer_text(peer: Dict[str, Any]) -> str:
    """One short line on how the peer is doing."""
    if peer.get("lost"):
        return "Left" if peer.get("left") else "Lost"
    info, proto = peer.get("info") or {}, peer.get("protocol")
    if proto == "lacp":
        state = info["actor"]["state"]
        if state & 0x80:
            return "Lost its partner"
        if state & 0x40:
            return "Has no partner"
        if state & 0x38 == 0x38:
            return "Up"
        return "In sync, not up" if state & 0x08 else "Negotiating"
    if proto == "vrrp":
        return f"VRID {info['vrid']} master, priority {info['priority']}"
    if proto == "igmp":
        groups = info.get("groups") or []
        if info.get("querier"):
            return "Asks for members (querier)"
        if not groups:
            return "Left its groups"
        more = f" and {len(groups) - 1} more" if len(groups) > 1 else ""
        return f"Joined {groups[0]}{more}"
    if proto == "pim":
        dr = info.get("dr_priority")
        return "Hello" + (f", DR priority {dr}" if dr is not None else "")
    if proto == "bfd":
        return info["state"] + (f" ({info['diag']})" if info.get("diag")
                                and info["state"] != "Up" else "")
    if peer.get("address"):
        return f"Mgmt {peer['address']}"
    return "Connected"


def _match(session: Dict[str, Any], peer: Dict[str, Any]) -> bool:
    """Whether a peer is one that this emulation talks to."""
    if (session.get("iface") != peer.get("iface")
            or session.get("protocol") != peer.get("protocol")):
        return False
    cfg, info = session.get("config") or {}, peer.get("info") or {}
    proto = peer["protocol"]
    if proto in ("lacp", "lldp"):
        return True                     # always the device on the cable
    # The cheap checks first: 500 sessions may meet 500 peers.
    if proto == "vrrp" and cfg.get("vrid") != info.get("vrid"):
        return False
    if proto == "bfd" and info.get("your_discriminator") not in (
            0, cfg.get("my_discriminator")):
        return False
    return (_vlan(cfg.get("vlan_id")) == peer.get("vlan")
            and _vlan(cfg.get("outer_vlan_id")) == peer.get("outer_vlan")
            and (proto != "bfd" or _same_address(
                cfg.get("dst_ip"), peer.get("address"))))


def _vlan(value: Any) -> Any:
    """A VLAN of a request, which may be text; None for untagged."""
    try:
        return int(value or 0) or None
    except (TypeError, ValueError):
        return value


def _slow_bfd(sessions: List[Dict[str, Any]],
              peers: List[Dict[str, Any]]) -> None:
    """RFC 5880 6.8.2: a peer sends no faster than we ask for. One that we
    asked to be slow is not lost because it is."""
    for s in sessions:
        cfg = s.get("config") or {}
        ours = cfg.get("required_min_rx_us") or 0
        if s.get("protocol") != "bfd" or not s.get("running") or ours <= 1e6:
            continue
        for p in peers:
            if (p["protocol"] == "bfd" and p["lost"] and not p["left"]
                    and p["age_s"] <= 1.2 * p["info"]["detect_mult"] * ours / 1e6
                    and _match(s, p)):
                p["lost"] = False


def _same_address(a, b) -> bool:
    try:
        return ipaddress.ip_address(str(a)) == ipaddress.ip_address(str(b))
    except ValueError:
        return False


def _sees_us(session: Dict[str, Any], peer: Dict[str, Any]) -> Optional[bool]:
    """Whether the peer's frames show that ours arrive. None: the protocol
    does not say it."""
    cfg, info = session.get("config") or {}, peer.get("info") or {}
    if peer.get("lost"):
        return None
    if peer["protocol"] == "lacp":
        partner = info["partner"]
        return (partner["system"] == str(cfg.get("system_mac") or "").lower()
                and partner["port"] == cfg.get("port_number"))
    if peer["protocol"] == "bfd":
        return info["your_discriminator"] == cfg.get("my_discriminator")
    return None


def _note(session: Dict[str, Any], peers: List[Dict[str, Any]]) -> str:
    """Why the two do not come together, where the frames show it."""
    ours = (session.get("config") or {}).get("version")
    for p in peers:
        theirs = p["info"].get("version")
        if p["protocol"] == "vrrp" and not p["lost"] and ours and theirs != ours:
            return f"speaks version {theirs}, this session version {ours}: they ignore each other"
    return ""


def describe(sessions: List[Dict[str, Any]], heard: List[Dict[str, Any]],
             lldp: Optional[Dict[str, List[Dict[str, Any]]]] = None,
             ports: Optional[List[Dict[str, Any]]] = None,
             listening: Optional[Dict[str, Dict[str, Any]]] = None,
             ) -> Dict[str, Any]:
    """Peers, ports and the peers of each running emulation."""
    def who(p):
        return (p["iface"], p["protocol"],
                str(p["info"].get("chassis_id", "")).lower(),
                str(p["info"].get("port_id", "")).lower())
    _slow_bfd(sessions, heard)
    # A goodbye that we heard is newer than what the service remembers. A
    # device that is only silent here is taken from the service.
    known = {who(p) for p in heard if p["protocol"] == "lldp"
             and (p["left"] or not p["lost"])}
    cards = {p["iface"] for p in ports or [] if p.get("card")}
    more = {who(p): p for p in _from_lldp_service(lldp or {}, cards)
            if who(p) not in known}
    peers = [p for p in heard
             if p["protocol"] != "lldp" or who(p) not in more]
    peers += more.values()

    macs = {}
    for port in ports or []:
        if port.get("mac"):
            macs.setdefault(port["mac"], port["iface"])
    on_cable: Dict[str, List[Dict[str, Any]]] = {}
    for p in peers:
        if p["protocol"] in ("lldp", "cdp") and not p["lost"]:
            on_cable.setdefault(p["iface"], []).append(p)
    for p in peers:
        p["text"] = peer_text(p)
        # Two ports of this server on one cable or one network.
        p["own_port"] = macs.get(p.get("mac") or "")
        if p["protocol"] == "lacp":
            # LACP names a device only by its MAC. LLDP comes from the same
            # cable and has the name; with several of them, only a matching
            # MAC tells which one it is.
            there = on_cable.get(p["iface"]) or []
            same = [n for n in there if str(n["info"].get(
                "chassis_id")).lower() == p["info"]["actor"]["system"]]
            there = same or (there if len(there) == 1 else [])
            if there:
                p["name"] = there[0]["name"]
                p["port"] = there[0]["port"] or p["port"]

    near: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for p in peers:
        near.setdefault((p["iface"], p["protocol"]), []).append(p)
    by_session = {}
    for s in sessions:
        if not s.get("running"):
            continue
        mine = [p for p in near.get((s.get("iface"), s.get("protocol")), ())
                if _match(s, p)]
        sees = [x for x in (_sees_us(s, p) for p in mine) if x is not None]
        by_session[s["session_id"]] = {
            "peers": [p["id"] for p in mine],
            "sees_us": any(sees) if sees else None,
            "note": _note(s, mine),
        }

    facts = []
    for port in ports or []:
        st = (listening or {}).get(port["iface"]) or {}
        facts.append({**port, "listening": bool(st.get("listening")),
                      "busy": bool(st.get("busy")),
                      "error": st.get("error") or ""})
    peers.sort(key=lambda p: (p["iface"], PROTOCOLS.index(p["protocol"])
                              if p["protocol"] in PROTOCOLS else 9, p["id"]))
    return {"peers": peers, "ports": facts, "sessions": by_session}


# ------------------------------------------------------------ for the server


def supported() -> bool:
    return sys.platform.startswith("linux") and hasattr(socket, "AF_PACKET")


def _running_ports() -> List[str]:
    from utils import l2_protocols
    return [s["iface"] for s in l2_protocols.list_sessions() if s["running"]]


FINDER = PeerFinder(session_ports=_running_ports)
