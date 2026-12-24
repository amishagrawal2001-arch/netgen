"""What a device leaves behind when Device Apply gives it another card, VLAN
or address.

Linux and FRR kept all of it. The former VLAN or card stayed in the routing
table (VRF) of the device with the former address on it, so a device that
moved had two interfaces in one network, and BGP went on over the former one.

Only what was this device's goes, and nothing that another device, a tunnel or
the server itself needs. The row tells what it had, and its container does:
that was made with the addresses of its day, and sets them again each time it
starts.
"""
import ipaddress
import logging
import os
import re
import subprocess
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Set

from utils import dpdk_bind_safety
from utils.vlan_names import _card as card_of, interface_of_device

logger = logging.getLogger(__name__)


class Place(NamedTuple):
    """The interface of a device, and what the device has on it."""
    interface: str
    card: str = ""                          # below the VLAN; "" when not known
    is_vlan: bool = False                   # made by Apply, not a card
    addresses: frozenset = frozenset()      # with their prefix length
    loopbacks: frozenset = frozenset()
    gateways: frozenset = frozenset()


class Link(NamedTuple):
    name: str       # Linux's own: a card can have more
    below: str
    master: str


def address_of(value: Any) -> Any:
    try:
        return ipaddress.ip_address(str(value or "").split("/")[0].strip())
    except ValueError:
        return None


def _with_mask(address: Any, mask: Any) -> Any:
    address, _, own = str(address or "").strip().partition("/")
    try:
        return ipaddress.ip_interface(f"{address}/{own or mask or (64 if ':' in address else 24)}")
    except ValueError:
        return None


def place(interface: str, card: Any, vlan: Any, addresses: Iterable, loopbacks: Iterable,
          gateways: Iterable = ()) -> Place:
    """`addresses`: (address, mask) pairs, with the empty ones."""
    return Place(interface, card_of(card), str(vlan or "0").strip() != "0",
                 frozenset(filter(None, (_with_mask(*pair) for pair in addresses))),
                 frozenset(filter(None, map(address_of, loopbacks))),
                 frozenset(filter(None, map(address_of, gateways))))


def of_row(row: Dict[str, Any]) -> Place:
    """The address of a DHCP client is a lease: it goes with the client."""
    lease = str(row.get("dhcp_mode") or "").lower() == "client"
    return place(
        interface_of_device(row), row.get("interface"), row.get("vlan"),
        [] if lease else [(row.get(f"{ip}_address"), row.get(f"{ip}_mask")) for ip in ("ipv4", "ipv6")],
        [row.get("loopback_ipv4"), row.get("loopback_ipv6")],
        [row.get("ipv4_gateway"), row.get("ipv6_gateway")])


def of_container(container: Any) -> Place:
    env = dict(entry.partition("=")[::2] for entry in reversed(container.attrs["Config"]["Env"]))
    return place(
        env.get("INTERFACE", ""), "", env.get("VLAN"),
        [(env.get("IP_ADDRESS"), env.get("IP_MASK")), (env.get("IPV6_ADDRESS"), env.get("IPV6_MASK"))],
        [env.get("LOOPBACK_IPV4"), env.get("LOOPBACK_IPV6")] if env.get("DHCP_MODE") != "client" else [])


def _vlan_of(name: str) -> str:
    """`vlan30` for `vlan30` and `vlan30-ens3f0`."""
    return (re.match(r"vlan\d+(?=-|$)", name) or [""])[0]


def find(row: Dict[str, Any], containers: Iterable[Any], now: Place) -> List[Place]:
    """What the device had and has no longer, one place for each interface.
    Empty when it is where it was."""
    was = of_row(row)
    if (was.card, _vlan_of(was.interface) or was.interface) == (now.card, _vlan_of(now.interface) or now.interface):
        was = was._replace(interface=now.interface)     # it can have another name after a reboot
    had = [was]
    for container in containers:
        made_for = of_container(container)
        if made_for.interface != was.interface and _vlan_of(made_for.interface) and (
                _vlan_of(made_for.interface) == _vlan_of(now.interface)):
            # Only the name: see remove_former_container()
            made_for = made_for._replace(interface=now.interface)
        had.append(made_for)
    found: Dict[str, Place] = {}
    for one in had:
        here = one.interface == now.interface
        gone = one._replace(
            addresses=one.addresses - (now.addresses if here else frozenset()),
            loopbacks=one.loopbacks - now.loopbacks,
            gateways=one.gateways - (now.gateways if here else frozenset()))
        if not here or gone.addresses or gone.loopbacks or gone.gateways:
            known = found.get(one.interface, gone)
            found[one.interface] = known._replace(
                addresses=known.addresses | gone.addresses, loopbacks=known.loopbacks | gone.loopbacks,
                gateways=known.gateways | gone.gateways)
    return [one for one in found.values() if one.interface]


def is_in_containers(found: Iterable[Place], now: Place) -> bool:
    """Does FRR have some of that too? (No container knows the gateways.)"""
    return any(one.interface != now.interface or one.addresses or one.loopbacks for one in found)


def _ip(*args: Any) -> subprocess.CompletedProcess:
    return subprocess.run(["ip", *map(str, args)], capture_output=True, text=True, timeout=10)


def _why(done: subprocess.CompletedProcess) -> str:
    return (done.stderr or "").strip().rstrip(".") or "see the server log"


def link_of(name: str) -> Any:
    """Its Link, or None when there is no such interface."""
    shown = _ip("-o", "link", "show", name)
    head = re.match(r"\d+: ([^:]+):", shown.stdout or "")
    if shown.returncode or not head:
        return None
    master = re.search(r" master (\S+)", shown.stdout)
    own, _, below = head[1].partition("@")
    return Link(own, below, master[1] if master else "")


def is_there(name: str) -> Any:
    """None when Linux does not tell."""
    try:
        return not _ip("link", "show", name).returncode
    except (OSError, subprocess.SubprocessError):
        return None


def is_there_for(device_id: str, address: str) -> bool:
    """Can this device use the address? Not when the server doesn't have it,
    and not when it is in the VRF of another device. Yes when Linux does not
    tell."""
    from utils.frr_docker import FRRDockerManager
    try:
        wanted = ipaddress.ip_address(address)
        shown = _ip("-o", "addr", "show", "to", f"{wanted}/{wanted.max_prefixlen}")
        if shown.returncode:
            return True
        names = re.findall(r"^\d+: (\S+)", shown.stdout, re.M)
        links = [link_of(name.partition("@")[0]) for name in names]
    except (OSError, TypeError, ValueError, subprocess.SubprocessError):
        return True
    own = FRRDockerManager._vrf_name(None, device_id)
    return any(link and (link.master == own or not link.master.startswith("vrf-")) for link in links)


def _on(name: str) -> List[Any]:
    """Its addresses, without the fe80:: ones that Linux makes."""
    found = re.findall(r"\binet6? (\S+)", _ip("-o", "addr", "show", "dev", name).stdout or "")
    return [address for address in (_with_mask(one, "") for one in found)
            if address and not (address.version == 6 and address.is_link_local)]


def _take_off(name: str, gone: Set[Any]) -> str:
    """Remove these addresses. Returns why one is still there, or ""."""
    before, error = _on(name), ""
    said = {address: _why(_ip("addr", "del", address, "dev", name)) for address in before if address in gone}
    # With the first address of a network Linux removes the others in it.
    there = _on(name) if said else before
    for address in before:
        if address in there:
            if address in said:
                error = f"{address} could not be removed from {name}: {said[address]}"
        elif address in said:
            logger.info("[FORMER PLACE] Removed %s from %s", address, name)
        elif name != "lo":      # (there another request can have removed it)
            _ip("addr", "add", address, *(["brd", "+"] if address.version == 4 else []), "dev", name)
    return error


def _drop_routes(name: str, gone: Set[Any], gateways: Iterable[Any], stays: Iterable[Any], vrf: str) -> None:
    """The routes that netgen set by hand, see _create_vrf() and Step 5 of
    Device Apply. They stay when the address goes."""
    networks = {address.network for address in [*stays, *_on(name)]}
    for address in gone if vrf else ():
        family = f"-{address.version}"
        _ip(family, "route", "del", "local", f"{address.ip}/{address.max_prefixlen}", "dev", name, "vrf", vrf)
        if address.network not in networks:
            _ip(family, "route", "del", address.network, "dev", name, "vrf", vrf)
    for gateway in gateways:
        family = f"-{gateway.version}"
        if vrf:
            _ip(family, "route", "del", "default", "via", gateway, "dev", name, "vrf", vrf)
        _ip(family, "route", "del", f"{gateway}/{gateway.max_prefixlen}", "dev", name)
        _ip(family, "neigh", "del", gateway, "dev", name)


def move_default_route(container: Any, device_id: str, former: Iterable[Any], gateway: str) -> None:
    """The default route over the gateway is one of FRR, set with BGP: Linux
    can't remove it, and with a second one the traffic is split."""
    from utils.frr_docker import FRRDockerManager
    from utils.ospf import container_exec_with_timeout
    vrf = FRRDockerManager._vrf_name(None, device_id)
    shown = container_exec_with_timeout(container, ["vtysh", "-c", "show running-config"], 10)
    has = re.findall(r"(?m)^ *ip route 0\.0\.0\.0/0 (\S+)", (shown.output or b"").decode("utf-8", "replace") if shown else "")
    lines = [f"no ip route 0.0.0.0/0 {one} vrf {vrf}" for one in former if str(one) in has]
    if lines and gateway:
        lines.append(f"ip route 0.0.0.0/0 {gateway} vrf {vrf}")
    if lines:
        container_exec_with_timeout(
            container, ["vtysh", "-c", "configure terminal", *(part for line in lines for part in ("-c", line))], 10)


def _user_of(name: str, device_id: str, now: str, others: Iterable[Dict[str, Any]], vrf: str) -> str:
    """What else needs this interface: another device, or an interface on top
    of it. "" for none."""
    from utils.vxlan import is_tunnel_of, tunnels_of
    for row in others:
        used = {card_of(row.get("interface")).split("@")[-1]}
        for tunnel in tunnels_of(row.get("vxlan_config")):
            for key in ("underlay_interface", "underlay_route_interface", "overlay_interface"):
                used.update(str(tunnel.get(key) or "").split("@"))
        if name in used or _vlan_of(name) == f"vlan{row.get('vlan') or 0}" and interface_of_device(row) == name:
            return row.get("device_name") or row["device_id"]
    try:
        entries = os.listdir(f"{dpdk_bind_safety.SYS_NET}/{name}")
    except OSError:
        entries = []
    return next((above for above in (entry[len("upper_"):] for entry in entries if entry.startswith("upper_"))
                 if above not in (vrf, now) and not is_tunnel_of(device_id, above)), "")


def take_back(name: str, device_id: str, card: str, others: Callable[[], Iterable[Dict[str, Any]]]) -> None:
    """Remove a VLAN interface that was just made for a device that does not
    move after all. FRR can take seconds to say so: it stays if another
    device has it by now, or has made one of that name on its own card."""
    try:
        made, below = link_of(name), link_of(card)
        if (made and below and made.below == below.name and not made.master and not _on(name)
                and not _user_of(name, device_id, "", others(), "")):
            _ip("link", "del", name)
    except Exception as exc:
        logger.warning(f"[FORMER PLACE] {name} was made and is not used: {exc}")


def leave(device_id: str, found: List[Place], row: Dict[str, Any], now: Place, others: List[Dict[str, Any]],
          needed: Dict[Any, str], server_needs: Callable[[List[str]], Set[str]]) -> List[str]:
    """Clean up what find() found, after FRR has forgotten it: it would set it
    again. `needed`: {address: what else needs it}. Returns what had to stay
    and why, for the user."""
    from utils.frr_docker import FRRDockerManager
    vrf, stayed = FRRDockerManager._vrf_name(None, device_id), []
    its_own, here = of_row(row), link_of(now.interface)
    here = here.name if here else now.interface

    def _split(addresses, on):
        """Those that go, after a note about the ones that stay."""
        still = [address for address in _on(on) if address in addresses and address.ip in needed]
        stayed.extend(f"{address} stays on {on}: {needed[address.ip]}" for address in still)
        return addresses - set(still), bool(still)

    # The VLANs first: a card with one on it stays in the VRF.
    for one in sorted(found, key=lambda one: not one.is_vlan):
        link = link_of(one.interface)
        if link is None:
            continue
        name, in_vrf = link.name, vrf if link.master == vrf else ""
        if name != here and not in_vrf and (
                # Another device has it by now, or only the container says
                # that it was the device's, or it is a VLAN of another card.
                link.master or one.interface != its_own.interface
                or one.is_vlan and link.below != getattr(link_of(its_own.card), "name", "")):
            continue
        # The address with another mask is the device's as well.
        former = {address.ip for address in one.addresses}
        gone = {address for address in _on(name) if address.ip in former} | one.addresses
        if name == here:
            gone -= now.addresses
        if server_needs([name]):
            stayed.extend(f"{address} stays on {name}: the server itself is reached over {name}"
                          for address in _on(name) if address in gone)
            continue
        gone, keeps = _split(gone, name)
        error = _take_off(name, gone)
        _drop_routes(name, gone, one.gateways, now.addresses if name == here else (), in_vrf)
        if name != here and not keeps:
            user = _user_of(name, device_id, here, others, vrf)
            if user or one.is_vlan and not in_vrf and _on(name):
                # (To take a card out of the VRF would cut off the VLANs on it
                # for a moment, and with them the devices there.)
                logger.info("[FORMER PLACE] %s stays, without the addresses of %s: %s", name, device_id,
                            f"{user} needs it" if user else "it has other addresses")
            elif one.is_vlan or in_vrf:
                done = _ip("link", "del", name) if one.is_vlan else _ip("link", "set", name, "nomaster")
                if done.returncode:
                    error = f"{name} could not be {'removed' if one.is_vlan else 'released'}: {_why(done)}"
                else:
                    logger.info("[FORMER PLACE] %s %s: %s is on %s now", "Removed" if one.is_vlan else "Released",
                                name, device_id, here)
        if error:
            stayed.append(error)

    theirs = {address_of(row.get(column)) for row in others for column in ("loopback_ipv4", "loopback_ipv6")}
    loopbacks = {ipaddress.ip_interface(address) for one in found for address in one.loopbacks
                 if address not in theirs and not address.is_loopback}
    if loopbacks:
        error = _take_off("lo", _split(loopbacks, "lo")[0])
        if error:
            stayed.append(error)
    return stayed
