"""What netgen changes on the server itself while devices run, and gives back.

* A device without a VLAN uses the network card as it is, and gives it its own
  MAC address and MTU. Both stayed on the card when the device was removed. An
  address of the server in the network of the device was taken off for good.
* FRR switches on IPv6 forwarding for the whole server. With it Linux no longer
  listens to router advertisements, and the server can lose its IPv6 default
  route. It stayed on after the last device.

The values of before are in a file: the server can be restarted in between.
"""
import json
import logging
import os
import subprocess
import threading
from typing import Any, Dict, Iterable, List, Optional

from utils.vlan_names import _card as card_of

logger = logging.getLogger(__name__)

FILE = "/var/lib/netgen-server/host-state.json"
FORWARDING = "/proc/sys/net/ipv6/conf/{}/forwarding"
_lock = threading.RLock()


def _read() -> Dict[str, Any]:
    try:
        with open(FILE) as f:
            kept = json.load(f)
        return kept if isinstance(kept, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(kept: Dict[str, Any]) -> None:
    try:
        os.makedirs(os.path.dirname(FILE), exist_ok=True)
        with open(FILE + ".tmp", "w") as f:
            json.dump(kept, f)
        os.replace(FILE + ".tmp", FILE)
    except OSError as exc:
        logger.warning(f"[HOST STATE] Could not write {FILE}: {exc}")


def _ip(*args: Any) -> subprocess.CompletedProcess:
    return subprocess.run(["ip", *map(str, args)], capture_output=True, text=True, timeout=10)


def link(name: str) -> Dict[str, Any]:
    """What Linux says about an interface, {} when it does not know it."""
    try:
        shown = _ip("-j", "link", "show", "dev", name)
        found = json.loads(shown.stdout or "[]") if not shown.returncode else []
        return found[0] if found and isinstance(found[0], dict) else {}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def mtu_limits(name: str) -> tuple:
    """(the smallest, the largest MTU of an interface), 0 when Linux says none"""
    try:
        found = json.loads(_ip("-d", "-j", "link", "show", "dev", name).stdout or "[]")[0]
        return int(found.get("min_mtu") or 0), int(found.get("max_mtu") or 0)
    except (OSError, ValueError, LookupError, AttributeError, subprocess.SubprocessError):
        return 0, 0


def own_mac(card: str, shown: Optional[Dict[str, Any]] = None) -> str:
    """The address that the card was made with. Linux names it apart only when
    the card has another one now."""
    shown = link(card) if shown is None else shown
    return str(shown.get("permaddr") or shown.get("address") or "").lower()


def is_on_card(row: Dict[str, Any], card: str) -> bool:
    """Is this device on the card itself, without a VLAN?"""
    return card_of(row.get("interface")) == card and str(row.get("vlan") or "0").strip() in ("", "0")


def _without_vlan(card: str, rows: Iterable[Dict[str, Any]]) -> bool:
    return any(is_on_card(row, card) for row in rows)


# ───────── the card

def _addresses(card: str) -> List[str]:
    """Those that somebody gave the card: not from DHCP or a router."""
    found = []
    for line in (_ip("-o", "addr", "show", "dev", card).stdout or "").splitlines():
        words = line.split()
        if "global" in words and not {"dynamic", "temporary", "mngtmpaddr"} & set(words):
            found += [words[n + 1] for n, word in enumerate(words[:-1]) if word in ("inet", "inet6")]
    return found


def note_card(card: str, others: Iterable[Dict[str, Any]], again: bool = False) -> List[str]:
    """Before a device without a VLAN changes the card. `others`: the devices
    of the server without this one; `again`: this one is on the card already.
    Returns the addresses that the server itself has there until then."""
    shown = link(card)
    if not shown:
        return []
    with _lock:
        kept = _read()
        cards = kept.setdefault("cards", {})
        if card in cards and (
                again or shown.get("address") != own_mac(card, shown) or _without_vlan(card, others)):
            return []   # what it has now is a device's
        anchors = (kept.get("anchors") or {}).get(card, [])
        cards[card] = {"mtu": shown.get("mtu"),
                       "addresses": [a for a in _addresses(card) if a not in anchors]}
        _write(kept)
        return cards[card]["addresses"]


def _link_local(mac: str) -> str:
    """The fe80:: address that Linux makes of a MAC address."""
    b = [int(part, 16) for part in mac.split(":")]
    b[0] ^= 2
    return "fe80::" + ":".join(f"{x:x}" for x in (
        b[0] << 8 | b[1], b[2] << 8 | 0xff, 0xfe << 8 | b[3], b[4] << 8 | b[5]))


def give_back_card(card: str, others: Iterable[Dict[str, Any]], mtu: Any = None) -> List[str]:
    """After a device without a VLAN has left the card. `mtu`: that of the
    device. Returns what could not be given back and why, for the user."""
    problems: List[str] = []
    with _lock:
        kept = _read()
        noted = kept.get("cards", {}).get(card)
        if noted is None or _without_vlan(card, others):
            return problems
        shown = link(card)
        if shown:
            had, own = str(shown.get("address") or "").lower(), own_mac(card, shown)
            if own and had != own:
                done = _ip("link", "set", card, "address", own)
                if done.returncode:
                    problems.append(f"{card} keeps the MAC address {had}: {(done.stderr or '').strip()}")
                else:
                    logger.info(f"[HOST STATE] {card} has its own MAC address {own} again")
                    if not _ip("-6", "addr", "del", f"{_link_local(had)}/64", "dev", card).returncode:
                        _ip("-6", "addr", "add", f"{_link_local(own)}/64", "dev", card, "scope", "link")
            wanted, now = noted.get("mtu"), shown.get("mtu")
            # Somebody else changed it meanwhile: then it stays. And a VLAN on
            # the card can't have more than the card.
            wanted = max([wanted or 0, *_mtu_of_vlans(card)]) if wanted else None
            if wanted and now != wanted and str(now) == str(mtu or now):
                done = _ip("link", "set", card, "mtu", wanted)
                if done.returncode:
                    problems.append(f"{card} keeps the MTU {now}: {(done.stderr or '').strip()}")
                else:
                    logger.info(f"[HOST STATE] {card} has the MTU {wanted} again")
            there = _addresses(card)
            for address in noted.get("addresses") or []:
                if address in there:
                    continue
                done = _ip("addr", "add", address, "dev", card)
                if done.returncode:
                    problems.append(f"{card} does not have the address {address} again: {(done.stderr or '').strip()}")
                else:
                    logger.info(f"[HOST STATE] {card} has the address {address} again")
        del kept["cards"][card]
        _write(kept)
    return problems


def user_chose_mtu(card: str, mtu: int) -> None:
    """The card keeps this one, also when its last device leaves."""
    with _lock:
        kept = _read()
        noted = kept.get("cards", {}).get(card)
        if noted is not None and noted.get("mtu") != mtu:
            noted["mtu"] = mtu
            _write(kept)


def _mtu_of_vlans(card: str) -> List[int]:
    try:
        shown = _ip("-j", "link", "show", "type", "vlan")
        return [int(one.get("mtu") or 0) for one in json.loads(shown.stdout or "[]") if one.get("link") == card]
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return []


# ───────── the addresses of DHCP servers

def note_anchor(interface: str, address: str) -> None:
    """netgen itself gave the interface this address, for a DHCP pool."""
    with _lock:
        kept = _read()
        anchors = kept.setdefault("anchors", {}).setdefault(interface, [])
        if address not in anchors:
            anchors.append(address)
            _write(kept)


def is_anchor(interface: str, address: str) -> bool:
    return address in (_read().get("anchors") or {}).get(interface, [])


def forget_anchor(interface: str, address: str) -> None:
    with _lock:
        if is_anchor(interface, address):
            kept = _read()
            kept["anchors"][interface].remove(address)
            _write(kept)


# ───────── IPv6 forwarding

def _forwarding() -> Optional[str]:
    try:
        with open(FORWARDING.format("all")) as f:
            return f.read().strip()
    except OSError:
        return None


def note_forwarding() -> None:
    """Before a container with FRR starts."""
    now = _forwarding()
    if now is None:
        return
    with _lock:
        kept = _read()
        # Off now: that is the server's own, whatever was noted before.
        if now == "0" or "ipv6_forwarding" not in kept:
            if kept.get("ipv6_forwarding") != now:
                kept["ipv6_forwarding"] = now
                _write(kept)


def give_back_forwarding() -> None:
    """After the last container with FRR has gone."""
    with _lock:
        kept = _read()
        was = kept.pop("ipv6_forwarding", None)
        if was is None:
            return
        if was == "0" and _forwarding() == "1":
            try:
                for name in ("all", "default"):     # `all` sets that of each interface too
                    with open(FORWARDING.format(name), "w") as f:
                        f.write("0")
                logger.info("[HOST STATE] IPv6 forwarding is off again: no device with FRR is left")
            except OSError as exc:
                logger.warning(f"[HOST STATE] IPv6 forwarding could not be switched off: {exc}")
                return
        _write(kept)
