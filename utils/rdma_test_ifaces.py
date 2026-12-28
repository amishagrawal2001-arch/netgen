"""utils/rdma_test_ifaces.py — v0.5.150 RDMA test-iface lifecycle.

Why this exists
---------------
When operators run RDMA Blast / Topology Test between two HCAs on
the SAME host (e.g. `rocep43s0f0 ↔ rocep43s0f1` on srv06), they
hit the classic Linux "same-host loopback" routing trap:

    Both HCAs' kernel ifaces (ens2f0np0, ens2f1np1) have IPs in the
    same subnet → the kernel routes A→B via `lo` instead of out f0
    and back in f1 → the RoCEv2 packet never crosses the wire →
    `Failed to modify QP to RTR — Unable to Connect the HCA's
    through the link`.

This module owns the temporary network config that makes the test
work, without polluting the operator's persistent setup:

* **Probe** — ask each HCA: kernel iface, port state, link layer,
  IP addresses, rp_filter, GIDs.
* **Validate** — given the operator's proposed (iface, CIDR) list,
  refuse what can harm the server or can't work: a card that is not
  one of an RDMA device or has the default route, an unusable
  address, same subnet on two ifaces of one host (the trap), a
  network that this server uses already.
* **Configure** — runtime-only: `ip addr add … label <iface>:ng`,
  optional rp_filter=0 on the card. Records first what it is about
  to do in `/etc/netgen/rdma-test-ifaces.json` so cleanup
  can find every IP we added, even after a crash.
* **Cleanup** — remove what netgen has set and nobody else tests
  over, restore rp_filter, drop the state entry.

Label convention
----------------
Every test IP we add carries the label `<iface>:ng` (e.g.
`ens2f0np0:ng`). This means:
* `ip addr show` shows the `ng` tag — operators can spot
  what we added.
* Cleanup removes no address that somebody else has set.
* After a crash every test IP can be found by its label. The name
  of a card with more than 12 characters leaves no room for one:
  there the state file is the only proof.

We deliberately never modify:
* Persistent files (`/etc/network/interfaces`, netplan YAML,
  NetworkManager, `/etc/sysctl.conf`). On reboot, everything we
  did is gone.
* Ifaces that already carry the operator's own IP. We refuse to
  layer a test IP on top of a production-looking address.

Privileges
----------
`ip addr` and `sysctl` need root. netgen-server runs with the
capabilities to do this (see v0.5.56 + the bind machinery). On
hosts without root, the apply step returns the underlying
`ip` command failure verbatim so the operator sees what's wrong.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import subprocess
import threading
import time
import uuid
from typing import Any, Collection, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────── constants

# Persisted state lives next to the DPDK bind registry; that
# directory already exists and is mode 0755 root:root.
STATE_PATH = "/etc/netgen/rdma-test-ifaces.json"

# Label suffix every test IP carries. The full label is
# `<iface>:ng`. Linux caps `ip addr label` at IFNAMSIZ (16
# chars incl. terminator → 15 usable). The label MUST start
# with the iface name, so suffix budget = 15 - len(iface) - 1.
# `ng` (2 chars) leaves room for iface names up to 12 chars —
# every modern predictable-name iface (ens2f0np0, enp4s0,
# rocep…) fits. Longer names skip the label and rely on the
# state file for cleanup.
LABEL_SUFFIX = "ng"

_NET_SYSFS = "/sys/class/net"
_IPV4_CONF = "/proc/sys/net/ipv4/conf"
_BOOT_ID = "/proc/sys/kernel/random/boot_id"

# One change of the addresses and the state file at a time.
_LOCK = threading.Lock()


# ─────────────────────────────────────────── shell helpers


def _run(cmd: List[str], check: bool = False) -> subprocess.CompletedProcess:
    """Thin wrapper around subprocess.run with logging.

    Tolerates a missing binary (macOS dev / test env without `ip`
    or `sysctl`) by returning a synthetic CompletedProcess with
    rc=127. Production Linux servers always have these, but the
    test env on a mac doesn't — failing the whole module to
    import on dev machines would be worse."""
    logger.debug("[rdma_test_ifaces] $ %s", " ".join(cmd))
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, check=check,
            timeout=10,
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(
            args=cmd, returncode=127, stdout="",
            stderr=f"{cmd[0]}: command not found",
        )


def _read_sys(path: str) -> Optional[str]:
    """Read a sysfs file. Returns None on any error."""
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except (OSError, FileNotFoundError):
        return None


# ─────────────────────────────────────────── probe


def _resolve_kernel_iface(hca: str) -> Optional[str]:
    """Map an RDMA HCA name (rocep43s0f0, mlx5_0) to its kernel
    Ethernet iface (ens2f0np0)."""
    from utils.rdma_perf import _list_net_ifaces
    # Multi-port HCAs may have multiple net entries; pick the
    # first deterministically (sorted by name).
    return next(iter(_list_net_ifaces(hca)), None)


def _rdma_cards() -> Set[str]:
    """The network cards of the RDMA devices, also the bonds and VLANs on them."""
    from utils.rdma_perf import _device_names, _gid_table, _list_net_ifaces, _port_numbers
    cards: Set[str] = set()
    for hca in _device_names():
        cards.update(_list_net_ifaces(hca))
        cards.update(row["ndev"] for port in _port_numbers(hca)
                     for row in _gid_table(hca, port))
    return cards - {""}


def _all_addresses() -> Optional[Dict[str, Dict[str, Any]]]:
    """{card: {"up": bool, "addresses": [{"cidr", "label"}]}}, or None when
    they can't be read."""
    r = _run(["ip", "-j", "addr", "show"])
    try:
        cards = json.loads(r.stdout) if r.returncode == 0 else None
    except json.JSONDecodeError:
        cards = None
    if cards is None:
        return None
    return {card["ifname"]: {
        "up": "UP" in (card.get("flags") or []),
        "addresses": [{"cidr": f"{a['local']}/{a['prefixlen']}", "label": a.get("label")}
                      for a in card.get("addr_info") or [] if a.get("local")],
    } for card in cards if card.get("ifname")}


def _iface_ip_addresses(iface: str) -> List[str]:
    """Return list of `CIDR` strings on the iface (e.g.
    ["10.0.0.5/24", "fe80::1/64"]). Uses `ip -j addr show`."""
    r = _run(["ip", "-j", "addr", "show", "dev", iface])
    if r.returncode != 0:
        return []
    try:
        data = json.loads(r.stdout)
    except json.JSONDecodeError:
        return []
    out: List[str] = []
    for entry in data:
        for info in entry.get("addr_info", []) or []:
            local = info.get("local")
            prefix = info.get("prefixlen")
            if local and prefix is not None:
                out.append(f"{local}/{prefix}")
    return out


def _own_rp_filter(iface: str) -> Optional[int]:
    """Read net.ipv4.conf.<iface>.rp_filter."""
    raw = _read_sys(f"{_IPV4_CONF}/{iface}/rp_filter")
    try:
        return int(raw) if raw is not None else None
    except ValueError:
        return None


def _iface_rp_filter(iface: str) -> Optional[int]:
    """The filter that works on a card: the larger one of its own value and
    that of "all"."""
    own = _own_rp_filter(iface)
    return None if own is None else max(own, _own_rp_filter("all") or 0)


def _set_rp_filter(iface: str, value: int) -> str:
    """"" or why not. Not with sysctl: it takes the dot in the name of a VLAN
    card for a slash."""
    try:
        with open(f"{_IPV4_CONF}/{iface}/rp_filter", "w") as f:
            f.write(str(value))
        return ""
    except OSError as exc:
        return str(exc)


def _hca_gids(hca: str, ib_port: int = 1) -> List[Dict[str, str]]:
    """Enumerate GIDs on /sys/class/infiniband/<hca>/ports/<port>/gids/.
    Returns a list of {index, gid, type, ndev}. Type discovered via
    the gid_attrs/types/<n> sysfs node (RoCEv1 vs RoCEv2)."""
    out: List[Dict[str, str]] = []
    base = f"/sys/class/infiniband/{hca}/ports/{ib_port}/gids"
    types_base = (
        f"/sys/class/infiniband/{hca}/ports/{ib_port}/gid_attrs/types"
    )
    ndevs_base = (
        f"/sys/class/infiniband/{hca}/ports/{ib_port}/gid_attrs/ndevs"
    )
    try:
        idx_files = sorted(
            os.listdir(base),
            key=lambda s: int(s) if s.isdigit() else 999,
        )
    except (OSError, FileNotFoundError):
        return out
    for idx_str in idx_files:
        gid = _read_sys(f"{base}/{idx_str}")
        if not gid or set(gid.replace(":", "")) == {"0"}:
            # Skip the all-zero placeholder GIDs.
            continue
        gtype = _read_sys(f"{types_base}/{idx_str}") or ""
        ndev = _read_sys(f"{ndevs_base}/{idx_str}") or ""
        out.append({
            "index": idx_str,
            "gid": gid,
            "type": gtype,
            "ndev": ndev,
        })
    return out


def _port_state(hca: str, ib_port: int = 1) -> Dict[str, str]:
    """Port state + link layer from
    /sys/class/infiniband/<hca>/ports/<port>/."""
    base = f"/sys/class/infiniband/{hca}/ports/{ib_port}"
    state_raw = _read_sys(f"{base}/state") or ""
    # sysfs returns e.g. "4: ACTIVE" or "1: DOWN".
    state = state_raw.split(":")[-1].strip().upper() if ":" in state_raw else state_raw.upper()
    link_layer = _read_sys(f"{base}/link_layer") or ""
    rate = _read_sys(f"{base}/rate") or ""
    return {
        "state": state,
        "link_layer": link_layer,
        "rate": rate,
    }


def probe_device(hca: str, ib_port: int = 1) -> Dict[str, Any]:
    """Top-level probe: collects everything the preflight UI needs
    to render a decision for one HCA."""
    iface = _resolve_kernel_iface(hca)
    port = _port_state(hca, ib_port)
    out: Dict[str, Any] = {
        "hca": hca,
        "ib_port": ib_port,
        "kernel_iface": iface,
        "mtu": int(_read_sys(f"/sys/class/net/{iface}/mtu") or 0) if iface else 0,
        "state": port.get("state"),
        "link_layer": port.get("link_layer"),
        "rate": port.get("rate"),
        "ip_addresses": _iface_ip_addresses(iface) if iface else [],
        "rp_filter": _iface_rp_filter(iface) if iface else None,
        "gids": _hca_gids(hca, ib_port),
    }
    return out


# ─────────────────────────────────────────── routing-table inspection


def _existing_routes() -> List[Dict[str, Any]]:
    """Return parsed `ip -j route show` for the main table.
    Each entry has at least {dst, dev, prefsrc?, scope?}."""
    r = _run(["ip", "-j", "route", "show"])
    if r.returncode != 0:
        return []
    try:
        return json.loads(r.stdout) or []
    except json.JSONDecodeError:
        return []


def _network_for_cidr(cidr: str) -> Optional[ipaddress.IPv4Network]:
    """Strict CIDR parse — returns None on malformed input. Uses
    strict=False so "10.0.0.5/24" parses to the 10.0.0.0/24 net."""
    try:
        return ipaddress.IPv4Network(cidr, strict=False)
    except (ValueError, ipaddress.NetmaskValueError):
        return None


def _cards_of(route: Dict[str, Any]) -> List[str]:
    return [hop["dev"] for hop in [route, *(route.get("nexthops") or [])] if hop.get("dev")]


def _used_networks(routes: List[Dict[str, Any]]) -> List[Tuple[ipaddress.IPv4Network, str]]:
    """(network, who has it) of the routes and of the addresses, as a card that
    is down has no routes. The largest first, without default routes."""
    used = []
    for route in routes:
        net = _network_for_cidr(route.get("dst") or "")
        if net is not None and net.prefixlen >= _SHORTEST_PREFIX:
            used += [(net, card) for card in
                     _cards_of(route) or [f"no card ({route.get('type') or 'no type'})"]]
    for card, seen in (_all_addresses() or {}).items():
        nets = [_network_for_cidr(a["cidr"]) for a in seen["addresses"]]
        used += [(net, card) for net in nets if net is not None]
    return sorted(dict.fromkeys(used), key=lambda one: one[0].prefixlen)


# ─────────────────────────────────────────── auto-pick subnets


def auto_pick_subnets(
    pair_count: int = 1,
    avoid_routes: Optional[List[Dict[str, Any]]] = None,
) -> List[Tuple[str, str]]:
    """Suggest `pair_count` pairs of /24 CIDRs that don't collide
    with any existing routes. Each pair is the two endpoints of a
    point-to-point RDMA test: `(server_cidr, client_cidr)`.

    Uses RFC 1918 candidate blocks starting at 10.142.0.0/16 — a
    range very rarely overlapping with operator infra. If that
    block collides, walks forward (10.143.0.0, 10.144.0.0, …).
    Not 10.42 and 10.43, which Kubernetes (k3s) uses.

    Returns list of (server_cidr, client_cidr) tuples like
    [("10.142.0.1/24", "10.142.0.2/24"), ...].
    """
    if avoid_routes is None:
        avoid_routes = _existing_routes()
    occupied_nets = [net for net, _card in _used_networks(avoid_routes)]
    pairs: List[Tuple[str, str]] = []
    octet = 142
    while len(pairs) < pair_count and octet < 250:
        candidate = ipaddress.IPv4Network(f"10.{octet}.0.0/24")
        if not any(candidate.overlaps(n) for n in occupied_nets):
            srv_cidr = f"10.{octet}.0.1/24"
            cli_cidr = f"10.{octet}.0.2/24"
            pairs.append((srv_cidr, cli_cidr))
        octet += 1
    return pairs


# ─────────────────────────────────────────── validation

_SHORTEST_PREFIX = 8


def _why_unusable(iface: str, cidr: str, addr: ipaddress.IPv4Interface,
                  rdma_cards: Set[str], default_cards: Set[str]) -> str:
    """Why this address or this card can't be used for a test, or ""."""
    if iface not in rdma_cards:
        return f"{iface} is not the card of an RDMA device"
    if iface in default_cards:
        return (f"{iface} has the default route of this server. A test address "
                "there could cut the server off")
    net, ip = addr.network, addr.ip
    if "/" not in cidr:
        return f"the length is missing, as in {cidr}/24"
    if net.prefixlen < _SHORTEST_PREFIX:
        return f"/{net.prefixlen} is too large a network. Use /24"
    if (ip.is_multicast or ip.is_loopback or ip.is_reserved
            or ip in ipaddress.IPv4Network("0.0.0.0/8")):
        return f"{ip} is not an address for a card"
    if net.prefixlen < 31 and ip in (net.network_address, net.broadcast_address):
        return f"{ip} is the first or last address of {net}, which no card can have"
    return ""


def _ip_in_cidr_list(ip: str, cidrs: List[str]) -> bool:
    """Is `ip` (bare address, no mask) inside any of `cidrs`?"""
    try:
        addr = ipaddress.IPv4Address(ip)
    except (ValueError, ipaddress.AddressValueError):
        return False
    for c in cidrs:
        net = _network_for_cidr(c)
        if net and addr in net:
            return True
    return False


def validate_user_ips(
    ifaces: List[Dict[str, str]],
) -> Dict[str, Any]:
    """Validate operator-supplied (iface, cidr) list.

    Returns
    -------
    {
      "ok": bool,                        # True iff no issues with severity="error"
      "issues": [
        {
          "iface": "ens2f0np0",
          "cidr":  "10.10.0.1/24",
          "severity": "error" | "warning",
          "message": "...",
        }, ...
      ],
    }

    Errors block apply; warnings surface but don't block.
    """
    issues: List[Dict[str, str]] = []
    existing_routes = _existing_routes()
    rdma_cards = _rdma_cards()
    default_cards = {card for r in existing_routes if r.get("dst") == "default"
                     for card in _cards_of(r)}

    # 1. Per-entry format + iface presence.
    parsed: List[Tuple[str, str, ipaddress.IPv4Interface]] = []
    for entry in ifaces:
        iface = (entry.get("name") or "").strip()
        cidr = (entry.get("cidr") or "").strip()
        if not iface:
            issues.append({
                "iface": "", "cidr": cidr,
                "severity": "error",
                "message": "missing iface name",
            })
            continue
        if not cidr:
            issues.append({
                "iface": iface, "cidr": "",
                "severity": "error",
                "message": "missing CIDR",
            })
            continue
        try:
            iface_addr = ipaddress.IPv4Interface(cidr)
        except (ValueError, ipaddress.NetmaskValueError) as e:
            issues.append({
                "iface": iface, "cidr": cidr,
                "severity": "error",
                "message": f"bad CIDR: {e}",
            })
            continue
        # Iface must exist.
        if not os.path.isdir(f"{_NET_SYSFS}/{iface}"):
            issues.append({
                "iface": iface, "cidr": cidr,
                "severity": "error",
                "message": f"iface {iface!r} not present",
            })
            continue
        why = _why_unusable(iface, cidr, iface_addr, rdma_cards, default_cards)
        if why:
            issues.append({"iface": iface, "cidr": cidr,
                           "severity": "error", "message": why})
            continue
        parsed.append((iface, cidr, iface_addr))

    # 2. Same-host same-subnet trap: two ifaces in one validate
    # call sharing a subnet is exactly the routing pitfall the
    # operator is trying to fix.
    nets_by_iface: Dict[str, ipaddress.IPv4Network] = {
        iface: iface_addr.network for iface, _, iface_addr in parsed
    }
    seen_nets: Dict[str, str] = {}
    for iface, net in nets_by_iface.items():
        key = str(net)
        if key in seen_nets:
            issues.append({
                "iface": iface, "cidr": str(net),
                "severity": "error",
                "message": (
                    f"same subnet ({net}) already used by "
                    f"{seen_nets[key]} — same-host same-subnet "
                    f"is the routing trap RDMA testing hits. "
                    f"Pick a different subnet for each iface."
                ),
            })
        else:
            seen_nets[key] = iface

    # 3. Existing-IP / existing-route conflicts.
    used = _used_networks(existing_routes)
    for iface, cidr, iface_addr in parsed:
        # The exact IP must not already be on another iface.
        existing = _iface_ip_addresses(iface)
        for ex_cidr in existing:
            ex_iface = ipaddress.IPv4Interface(ex_cidr) if "." in ex_cidr else None
            if ex_iface is None:
                continue
            if str(ex_iface.ip) == str(iface_addr.ip):
                issues.append({
                    "iface": iface, "cidr": cidr,
                    "severity": "warning",
                    "message": (
                        f"{iface_addr.ip} already on {iface}. If netgen "
                        f"has set it, both tests use it"
                    ),
                })
                break
        # The proposed network must not overlap a different
        # iface's route (would steal traffic).
        hit = next((f"{net} on {card}" for net, card in used
                    if card != iface and net.overlaps(iface_addr.network)), None)
        if hit:
            issues.append({
                "iface": iface, "cidr": cidr,
                "severity": "error",
                "message": (
                    f"overlaps route {hit}: this server uses "
                    f"that network already. Pick another one"
                ),
            })

    has_error = any(i["severity"] == "error" for i in issues)
    return {"ok": not has_error, "issues": issues}


# ─────────────────────────────────────────── apply / cleanup


def _label_for(iface: str) -> Optional[str]:
    """Return the label string to use, or None if iface name is
    too long (the kernel caps labels at 15 chars, and the prefix
    must equal the iface name)."""
    cand = f"{iface}:{LABEL_SUFFIX}"
    return cand if len(cand) <= 15 else None


def address_is_gone(removal: subprocess.CompletedProcess) -> bool:
    """Did this `ip addr del` leave the address off the card? The kernel
    removes the other addresses of a network with its first one, and then
    does not know them any more."""
    return removal.returncode == 0 or bool(re.search(
        "Cannot assign requested address|Address not found",
        removal.stderr or ""))


def _on_card(cards: Dict[str, Dict[str, Any]], iface: str, cidr: str
             ) -> Optional[Dict[str, Any]]:
    """The address on the card: {"cidr", "label"}, or None."""
    return next((a for a in (cards.get(iface) or {}).get("addresses", ())
                 if a["cidr"] == cidr), None)


def _entries_now(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """What was set since the server booted. An older netgen has not noted
    the boot: then only the label proves that an address is ours."""
    boot = _read_sys(_BOOT_ID)
    return [e for rec in records if rec.get("boot_id") == boot
            for e in rec.get("applied") or []]


def _is_ours(there: Dict[str, Any], iface: str, entries: List[Dict[str, Any]]) -> bool:
    """Has netgen set this address? By its label, or by the record of a card
    whose name is too long for one."""
    label = _label_for(iface)
    if label:
        return there["label"] == label
    return any(e["iface"] == iface and e["cidr"] == there["cidr"] for e in entries)


def _read_state() -> Dict[str, Any]:
    """Load persistent state. Returns the default skeleton when
    the file doesn't exist or is unreadable. Without the records from
    before a reboot: it has taken their addresses away, and one that is
    there now is somebody else's."""
    try:
        with open(STATE_PATH, "r") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {"records": []}
        boot = _read_sys(_BOOT_ID)
        data["records"] = [rec for rec in data.get("records") or []
                           if rec.get("boot_id") in (None, boot)]
        return data
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {"records": []}


def _write_state(data: Dict[str, Any]) -> None:
    """Atomic state write (tmp + os.replace, same pattern as the
    DPDK bind registry)."""
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, STATE_PATH)


def apply_test_config(
    ifaces: List[Dict[str, str]],
    disable_rp_filter: bool = True,
) -> Dict[str, Any]:
    """Apply runtime test IPs + optional rp_filter relaxation.

    Returns a state record:
        {
          "state_id": "<uuid>",
          "applied_at": <unix_ts>,
          "boot_id": "<id of this boot of the server>",
          "applied": [
            {"iface": "ens2f0np0",
             "cidr": "10.142.0.1/24",
             "label": "ens2f0np0:ng",
             "prev_rp_filter": 1,
             "rp_filter_changed": True,
             "was_down": False},
            ...
          ],
          "errors": [...],
        }

    An address that another record of netgen holds already is shared: it
    goes away with the last one. Persists to STATE_PATH. The returned
    `state_id` is what the caller passes back to `cleanup_test_config`
    to undo.
    """
    with _LOCK:
        return _apply(ifaces, disable_rp_filter)


def _apply(ifaces: List[Dict[str, str]], disable_rp_filter: bool) -> Dict[str, Any]:
    data = _read_state()
    cards = _all_addresses() or {}
    held = _entries_now(data["records"])
    record: Dict[str, Any] = {
        "state_id": uuid.uuid4().hex[:12],
        "applied_at": int(time.time()),
        "boot_id": _read_sys(_BOOT_ID),
        "applied": [],
        "errors": [],
    }

    def failed(iface: str, cidr: str, message: str) -> None:
        record["errors"].append({"iface": iface, "cidr": cidr, "message": message})

    for entry in ifaces:
        iface = (entry.get("name") or "").strip()
        cidr = (entry.get("cidr") or "").strip()
        if not iface or not cidr:
            failed(iface, cidr, "missing iface or CIDR")
            continue
        there = _on_card(cards, iface, cidr)
        if there and not _is_ours(there, iface, held):
            failed(iface, cidr, "is on this card already, and netgen has not set it")
            continue
        previous = _own_rp_filter(iface)
        record["applied"].append({
            "iface": iface,
            "cidr": cidr,
            "label": _label_for(iface),
            "prev_rp_filter": previous,
            "rp_filter_changed": disable_rp_filter and bool(previous),
            "was_down": iface in cards and not cards[iface]["up"],
        })
    # The record first: after a crash it says what has to go.
    data["records"].append(record)
    _write_state(data)
    for entry in list(record["applied"]):
        iface, cidr = entry["iface"], entry["cidr"]
        if not _on_card(cards, iface, cidr):
            cmd = ["ip", "addr", "add", cidr, "dev", iface]
            if entry["label"]:
                cmd += ["label", entry["label"]]
            r = _run(cmd)
            if r.returncode != 0:
                record["applied"].remove(entry)
                failed(iface, cidr, r.stderr.strip() or r.stdout.strip()
                       or "ip addr add failed")
                continue
        if disable_rp_filter:
            error = _set_rp_filter(iface, 0)
            if error:
                entry["rp_filter_changed"] = False
                failed(iface, cidr, f"rp_filter: {error}")
            elif _iface_rp_filter(iface) == 1:
                failed(iface, cidr, "rp_filter is still 1, as net.ipv4.conf.all.rp_filter "
                                    "is 1 on this server. Netgen does not change that")
        # Bring iface up if it's not already.
        _run(["ip", "link", "set", "dev", iface, "up"])
    if not record["applied"]:
        data["records"].remove(record)
    _write_state(data)
    return record


def cleanup_test_config(
    state_id: Optional[str] = None,
    orphans: bool = False,
    in_use: Collection[Optional[str]] = (),
) -> Dict[str, Any]:
    """Remove test IPs + restore rp_filter for one record (when
    state_id is given) or ALL records and orphans (when state_id is
    None), or only the orphans. A card that was down goes down again,
    but not one of ``in_use`` or one that has got another address.

    Returns {"ok": bool, "removed": [...], "kept": [...], "errors": [...]}.
    "kept": what stays, as another test or its owner needs it.
    """
    with _LOCK:
        return _cleanup(state_id, orphans, in_use)


def _cleanup(state_id: Optional[str], orphans: bool,
             in_use: Collection[Optional[str]]) -> Dict[str, Any]:
    data = _read_state()
    records = data.get("records") or []
    cards = _all_addresses()
    if cards is None:
        return {"ok": False, "removed": [], "kept": [], "errors": [
            {"iface": "", "cidr": "", "message": "ip can't read the addresses of this server"}]}
    keep: List[Dict[str, Any]] = []
    removed: List[Dict[str, Any]] = []
    kept: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    held = _entries_now(records)
    left_over = _orphans(cards, held)

    def remove(iface: str, cidr: str) -> bool:
        r = _run(["ip", "addr", "del", cidr, "dev", iface])
        if not address_is_gone(r):
            errors.append({"iface": iface, "cidr": cidr,
                           "message": r.stderr.strip() or "ip addr del failed"})
            return False
        removed.append({"iface": iface, "cidr": cidr})
        return True

    for rec in records:
        if orphans or (state_id is not None and rec.get("state_id") != state_id):
            keep.append(rec)
            continue
        # v0.5.355 (audit rdma-cleanup-drop-on-err): pre-fix, this
        # loop never re-appended the record to `keep` — every
        # matched record was silently dropped from state, whether or
        # not any `ip addr del` succeeded. Now: track which entries
        # actually got removed, keep the record with only the
        # SURVIVING (error-still-orphaned) entries so a later
        # cleanup pass can retry them, drop the record entirely
        # only when every entry cleaned successfully.
        _surviving: List[Dict[str, Any]] = []
        for entry in rec.get("applied", []):
            iface, cidr = entry.get("iface", ""), entry.get("cidr", "")
            place = {"iface": iface, "cidr": cidr}
            there = _on_card(cards, iface, cidr)
            ours = there and _is_ours(there, iface, held)
            known = any(e is entry for e in held)
            held = [e for e in held if e is not entry]
            others = [e for e in held if e["iface"] == iface]
            if there and (not ours or any(e["cidr"] == cidr for e in others)):
                kept.append(place)
            elif not there:
                removed.append(place)
            elif not remove(iface, cidr):
                _surviving.append(entry)
                continue
            if known or ours:       # else maybe from before a reboot
                _undo_card(entry, others, in_use)
        if _surviving:
            # v0.5.355: retain the record with only the failed
            # entries so a later cleanup pass can retry. Drop it
            # entirely if every entry cleaned successfully.
            _retained = dict(rec)
            _retained["applied"] = _surviving
            keep.append(_retained)
    data["records"] = keep
    _write_state(data)
    if orphans or state_id is None:
        for place in left_over:
            remove(place["iface"], place["cidr"])
    return {"ok": not errors, "removed": removed, "kept": kept, "errors": errors}


def _undo_card(entry: Dict[str, Any], others: List[Dict[str, Any]],
               in_use: Collection[Optional[str]]) -> None:
    """Put rp_filter and the state of the card back as they were, or leave that
    to another test that still uses the card."""
    iface, previous = entry["iface"], entry.get("prev_rp_filter")
    if others:
        if entry.get("rp_filter_changed") and not others[0].get("rp_filter_changed"):
            others[0].update(rp_filter_changed=True, prev_rp_filter=previous)
        others[0]["was_down"] = others[0].get("was_down") or entry.get("was_down")
        return
    if entry.get("rp_filter_changed") and isinstance(previous, int):
        _set_rp_filter(iface, previous)
    if entry.get("was_down") and iface not in in_use:
        now = (_all_addresses() or {}).get(iface)
        if now and all(a["cidr"].startswith("fe80:") for a in now["addresses"]):
            _run(["ip", "link", "set", "dev", iface, "down"])


# ─────────────────────────────────────────── crash-recovery scan


def _orphans(cards: Dict[str, Dict[str, Any]],
             entries: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    known = {(e["iface"], e["cidr"]) for e in entries}
    return [{"iface": iface, "cidr": a["cidr"]}
            for iface, card in cards.items() for a in card["addresses"]
            if a["label"] == f"{iface}:{LABEL_SUFFIX}" and (iface, a["cidr"]) not in known]


def find_orphan_test_ips() -> List[Dict[str, str]]:
    """Addresses with netgen's label that aren't in our state file:
    leftovers from a crash of an older netgen-server."""
    return _orphans(_all_addresses() or {}, _entries_now(_read_state()["records"]))


def list_test_ips() -> List[Dict[str, Any]]:
    """The test addresses that are there now: {iface, cidr, state_id,
    applied_at}. The last two are None for one without a record."""
    cards = _all_addresses() or {}
    records = _read_state()["records"]
    boot = _read_sys(_BOOT_ID)
    known = [{"iface": e["iface"], "cidr": e["cidr"], "state_id": rec["state_id"],
              "applied_at": rec.get("applied_at")}
             for rec in records if rec.get("boot_id") == boot
             for e in rec.get("applied") or [] if _on_card(cards, e["iface"], e["cidr"])]
    return known + [{**place, "state_id": None, "applied_at": None}
                    for place in _orphans(cards, known)]
