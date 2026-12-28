"""Which network cards must not be taken away from the operator.

Binding a card to DPDK, switching it off, resetting it or removing its
address cuts everybody off when that card carries the management network.
Operators have locked themselves out of a server this way more than once.

A card is protected when

  * the server's default route (IPv4 or IPv6) goes over it. One that an
    IPv6 router announced counts only when the server has no other: every
    router on a test network announces one,
  * the connection this request came in on goes over it, or
  * an SSH session that started the server goes over it,

and also when one of these runs over a VLAN, bond or bridge that sits on
top of the card.

The functions here only answer the question. The endpoints refuse with
HTTP 409; when the check itself does not work they refuse as well
(``SafetyCheckError``), because "could not tell" is not "safe".
"""

from __future__ import annotations

import ipaddress
import os
import re
from typing import Dict, Iterable, List, Optional, Set, Tuple

SYS_NET = "/sys/class/net"
SYS_PCI = "/sys/bus/pci/devices"
IF_INET6 = "/proc/net/if_inet6"

# These hand a card to DPDK; Linux has no name for it then.
DPDK_DRIVERS = ("vfio-pci", "igb_uio", "uio_pci_generic")


class SafetyCheckError(Exception):
    """The check could not be done, so nobody knows if the card is safe.

    ``detail`` is what the failed command said.
    """

    def __init__(self, message: str, detail: str = ""):
        super().__init__(message)
        self.detail = detail


def _default_run(cmd):
    import subprocess
    return subprocess.run(cmd, capture_output=True, text=True, timeout=5)


def _ip(args: List[str], run=None) -> str:
    """Output of an ``ip`` command. Raises when it could not be read."""
    cmd = ["ip", *args]
    try:
        result = (run or _default_run)(cmd)
    except Exception as exc:
        raise SafetyCheckError(f"'{' '.join(cmd)}' failed: {exc}") from exc
    if getattr(result, "returncode", 0):
        detail = (getattr(result, "stderr", "") or "").strip()
        raise SafetyCheckError(
            f"'{' '.join(cmd)}' failed: {detail or 'no details'}", detail)
    return getattr(result, "stdout", "") or ""


def main_name(name: Optional[str], run=None) -> Optional[str]:
    """The kernel's own name of a card, or None when there is no such card.

    A card can have more names: ``enp1s0f0`` for ``eno1``, and ``ip`` even
    takes ``if2`` for the second one. So ``ip`` itself is asked which card
    it would touch. Raises when it does not answer.
    """
    name = str(name or "").strip().split("@", 1)[0]
    if not name:
        return None
    try:
        words = _ip(["-o", "link", "show", "dev", name], run).split()
    except SafetyCheckError as exc:
        if "does not exist" in exc.detail or \
                "Cannot find device" in exc.detail:
            return None
        raise
    if len(words) < 2:
        raise SafetyCheckError(f"'ip' did not say which card {name} is")
    return words[1].rstrip(":").split("@", 1)[0]


def _devs(text: str) -> List[str]:
    """Every name that follows ``dev``: a route over two cards has two."""
    words = text.split()
    return [words[i + 1].split("@", 1)[0]
            for i, word in enumerate(words[:-1]) if word == "dev"]


def _resolve_underlying_ifaces(iface: str) -> Set[str]:
    """``iface`` plus every interface it runs on, down to the cards.

    ``br0`` on ``bond0.100`` on ``eno1`` + ``eno2`` gives all of them.
    Parts that cannot be read are left out.
    """
    out: Set[str] = {iface}
    todo = [iface] if iface else []
    while todo:
        for lower in _direct_lower_ifaces(todo.pop()):
            if lower not in out:
                out.add(lower)
                todo.append(lower)
    return out


def _direct_lower_ifaces(iface: str) -> Set[str]:
    out: Set[str] = set()
    # VLAN: /proc/net/vlan/<name> holds "Device: <parent>".
    try:
        vlan_path = f"/proc/net/vlan/{iface}"
        if os.path.exists(vlan_path):
            with open(vlan_path, "r") as f:
                for line in f:
                    if line.strip().startswith("Device:"):
                        out.add(line.split(":", 1)[1].strip())
                        break
    except Exception:
        pass
    try:
        slaves_path = f"{SYS_NET}/{iface}/bonding/slaves"
        if os.path.exists(slaves_path):
            with open(slaves_path, "r") as f:
                out.update(f.read().split())
    except Exception:
        pass
    try:
        brif_dir = f"{SYS_NET}/{iface}/brif"
        if os.path.isdir(brif_dir):
            out.update(os.listdir(brif_dir))
    except Exception:
        pass
    # Every other stacked device (macvlan, team, VRF ...).
    try:
        for entry in os.listdir(f"{SYS_NET}/{iface}"):
            if entry.startswith("lower_"):
                out.add(entry[len("lower_"):])
    except Exception:
        pass
    out.discard("")
    return out


def _directly_above(iface: str) -> List[str]:
    try:
        return sorted(entry[len("upper_"):]
                      for entry in os.listdir(f"{SYS_NET}/{iface}")
                      if entry.startswith("upper_"))
    except OSError as exc:
        raise SafetyCheckError(
            f"what runs on {iface} could not be read: {exc}") from exc


def names_above(iface: str) -> List[str]:
    """Every interface that runs on this one: ``vlan104``, then the bridge
    that it is a port of."""
    out: List[str] = []
    todo = [iface]
    while todo:
        for name in _directly_above(todo.pop(0)):
            if name not in out:
                out.append(name)
                todo.append(name)
    return out


def _kind_of(iface: str) -> str:
    try:
        with open(f"{SYS_NET}/{iface}/uevent") as f:
            return dict(line.split("=", 1) for line in f.read().splitlines()
                        if "=" in line).get("DEVTYPE", "")
    except OSError:
        return ""


def _routes_over(names: List[str], run=None) -> List[str]:
    """The routes over these cards, or only their number when there are many.
    Without those that Linux makes itself for an address or an IPv6 router."""
    out: List[str] = []
    for family in ("-4", "-6") if os.path.exists(IF_INET6) else ("-4",):
        for line in _ip([family, "-o", "route", "show"], run).splitlines():
            if not line.startswith("fe80:") \
                    and not re.search(r"\bproto (kernel|ra)\b", line) \
                    and not set(names).isdisjoint(_devs(line)):
                via = re.search(r"\bvia (?:inet6 )?(\S+)", line)
                out.append(f"route {line.split()[0]}"
                           + (f" via {via[1]}" if via else ""))
    return out if len(out) <= 5 else [f"{len(out)} routes"]


def card_use(names: Iterable[str], run=None) -> List[str]:
    """What Linux has on a card and loses when DPDK takes it, as words for
    people: its addresses, its VLANs, the bond or bridge that it is part of,
    its routes. Raises when that can't be read."""
    names = sorted(set(names))
    if not names:
        return []
    addresses: Dict[str, List[str]] = {}
    for line in _ip(["-o", "addr", "show"], run).splitlines():
        words = line.split()
        # Every card that is up has an fe80 address.
        if len(words) > 3 and words[2] in ("inet", "inet6") \
                and not words[3].startswith("fe80:"):
            # The network gave a dynamic one, for a time.
            addresses.setdefault(words[1].split("@", 1)[0], []).append(
                words[3] + (" (dynamic)" if "dynamic" in words else ""))
    out: List[str] = []
    for name in names:
        out += [f"address {address}" for address in addresses.get(name, ())]
        for upper in _directly_above(name):
            on_it = [address for part in [upper, *names_above(upper)]
                     for address in addresses.get(part, ())]
            what = {"vlan": "VLAN {}", "bond": "member of the bond {}",
                    "bridge": "port of the bridge {}"}.get(
                        _kind_of(upper), "used by {}").format(upper)
            out.append(what + (f" ({', '.join(on_it)})" if on_it else ""))
    return out + _routes_over(names, run)


def other_mtu(names: Iterable[str]) -> List[str]:
    """The packet size of a card when it is not the usual one, as card_use()
    writes it. It is lost too, but it is no reason to ask."""
    out: List[str] = []
    for name in sorted(set(names)):
        try:
            with open(f"{SYS_NET}/{name}/mtu") as f:
                mtu = f.read().strip()
        except OSError:
            continue
        if mtu != "1500":
            out.append(f"MTU {mtu}")
    return out


_PCI_ADDRESS = re.compile(r"[0-9a-f]{4,}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]")


def _where_it_sits(iface: str) -> Tuple[Optional[str], List[str]]:
    """The PCI device that carries a card, and what lies between them.

    An ordinary card is that device. The card of a virtual machine is one
    level below, at .../0000:00:03.0/virtio0, and a USB one is further down.
    PCI bridges come before it in the path, so the last address counts.
    """
    path = os.path.realpath(f"{SYS_NET}/{iface}/device").split(os.sep)
    for i in range(len(path) - 1, -1, -1):
        if _PCI_ADDRESS.fullmatch(path[i]):
            return path[i], path[i + 1:]
    return None, []


def pci_of_iface(iface: str) -> Optional[str]:
    """PCI address of a card that DPDK can take. None for one that is only a
    part of the device there: a USB port, or a slice of a bigger card."""
    pci, below = _where_it_sits(iface)
    whole = not below or len(below) == 1 and below[0].startswith("virtio")
    return pci if whole else None


def ifaces_by_pci() -> Dict[str, Set[str]]:
    """{PCI address: names of the cards at it or on it}."""
    try:
        names = os.listdir(SYS_NET)
    except OSError as exc:
        raise SafetyCheckError(
            f"the network cards could not be read: {exc}") from exc
    out: Dict[str, Set[str]] = {}
    for name in names:
        pci = _where_it_sits(name)[0]
        if pci:
            out.setdefault(pci, set()).add(name)
    return out


def is_network_card(pci: str) -> Optional[bool]:
    """Is the device at this PCI address a network card (class 02)? None
    when nobody can say."""
    try:
        with open(f"{SYS_PCI}/{pci}/class") as f:
            kind = f.read().strip()
    except OSError:
        return None
    return kind.startswith("0x02") if kind else None


def _driver(pci: str) -> str:
    link = f"{SYS_PCI}/{pci}/driver"
    return os.path.basename(os.path.realpath(link)) \
        if os.path.lexists(link) else ""


def held_by_dpdk(pci: str) -> bool:
    return _driver(pci) in DPDK_DRIVERS


def _linux_uses(pci: str) -> bool:
    """Has this network device a driver that is not one for DPDK?"""
    return bool(_driver(pci)) and not held_by_dpdk(pci) \
        and is_network_card(pci) is not False


def ifaces_for_pci(pci: Optional[str],
                   known: Optional[Dict[str, Set[str]]] = None) -> Set[str]:
    """Names the kernel gives the card at this PCI address. ``known``: what
    ifaces_by_pci() said, for a caller that asks about many cards.

    Empty when the card has none, for example because DPDK owns it. Raises
    when it must have one, and it was not found.
    """
    if not pci:
        return set()
    names = (ifaces_by_pci() if known is None else known).get(pci, set())
    if not names and _linux_uses(pci):
        raise SafetyCheckError(
            f"Linux uses the card at {pci}, but its name was not found")
    return set(names)


def permanent_mac(name):
    """The address that is built into a card, or "". A bond gives all its
    cards the same one for as long as they are in it."""
    # The program that binds the cards at boot has a copy of this function.
    import array
    import fcntl
    import socket
    import struct
    data = array.array("B", struct.pack("II32s", 0x20, 32, b""))
    where = struct.pack("16sP", str(name).encode(), data.buffer_info()[0])
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            fcntl.ioctl(sock, 0x8946, where)    # ethtool -P
    except OSError:
        return ""
    size = struct.unpack("I", data[4:8].tobytes())[0]
    address = data[8:8 + min(size, 32)].tobytes()
    return address.hex(":") if any(address) else ""


# The DHCP client of a device gives its default route this metric, and further
# ones the numbers after it. Any route of the server itself wins over it.
CLIENT_ROUTE_METRIC = 4242000


def _of_a_dhcp_client(route: str) -> bool:
    metric = re.search(r"\bmetric (\d+)", route)
    return bool(metric) and 0 <= int(metric[1]) - CLIENT_ROUTE_METRIC < 100


def collect_default_route_ifaces(run=None) -> Dict[str, str]:
    """{interface: why it counts} for the default routes, IPv4 and IPv6.
    The one of a device's DHCP client is not the server's way in."""
    set_here: List[str] = []
    for line in _ip(["-o", "route", "show", "default"], run).splitlines():
        if not _of_a_dhcp_client(line):
            set_here.extend(_devs(line))
    announced: List[str] = []
    # Without IPv6 in the kernel the second command fails, and there is
    # nothing to protect.
    if os.path.exists(IF_INET6):
        for line in _ip(["-6", "-o", "route", "show", "default"],
                        run).splitlines():
            by_router = "proto ra" in " ".join(line.split())
            (announced if by_router else set_here).extend(_devs(line))
    if set_here:
        return dict.fromkeys(set_here, DEFAULT_ROUTE)
    return dict.fromkeys(announced, ANNOUNCED_ROUTE)


def _gateways(text: str) -> List[str]:
    words = text.replace("\\", " ").split()      # -o: one line for each route
    return [words[i + 1] for i, word in enumerate(words[:-1]) if word == "via"]


def collect_default_gateways(iface: Optional[str] = None, family: str = "-4",
                             run=None) -> List[str]:
    """The routers of every default route in the server's own table, or of
    those that go over ``iface``."""
    over = ["dev", iface] if iface else []
    return _gateways(_ip([family, "-o", "route", "show", "default", *over],
                         run))


def _clean_address(address: Optional[str]) -> str:
    """'::ffff:10.0.0.1' and 'fe80::1%eno1' as plain addresses."""
    text = str(address or "").strip().split("%", 1)[0]
    try:
        parsed = ipaddress.ip_address(text)
    except ValueError:
        return ""
    mapped = getattr(parsed, "ipv4_mapped", None)
    return str(mapped or parsed)


def collect_route_iface(address: Optional[str], run=None) -> Optional[str]:
    """Interface over which packets to ``address`` leave.

    None for an address on this server: that caller uses no card.
    """
    text = str(address or "").strip()
    if "%" in text:  # a link-local address names its interface itself
        return text.split("%", 1)[1] or None
    text = _clean_address(text)
    if not text or ipaddress.ip_address(text).is_loopback:
        return None
    devs = _devs(_ip(["-o", "route", "get", text], run))
    if not devs:
        raise SafetyCheckError(f"no route to {text} was found")
    return None if devs[0] == "lo" else devs[0]


def collect_address_iface(address: Optional[str], run=None) -> Optional[str]:
    """Interface that carries ``address``, one of this server's own."""
    text = _clean_address(address)
    if not text or ipaddress.ip_address(text).is_loopback:
        return None
    for line in _ip(["-o", "addr", "show"], run).splitlines():
        words = line.split()
        if len(words) < 4 or words[2] not in ("inet", "inet6"):
            continue
        if _clean_address(words[3].split("/", 1)[0]) == text:
            name = words[1].split("@", 1)[0]
            return None if name == "lo" else name
    return None


def collect_ssh_client_iface(ssh_client_env: Optional[str],
                             run=None) -> Optional[str]:
    """Interface of the SSH session in ``$SSH_CLIENT``, if there is one."""
    parts = str(ssh_client_env or "").split()
    if not parts:
        return None
    return collect_route_iface(parts[0], run)


DEFAULT_ROUTE = "the server's default route goes over it"
ANNOUNCED_ROUTE = ("the server has no other default route than the one that "
                   "an IPv6 router announced on it")
THIS_CONNECTION = "you are connected to the server through it"
SSH_SESSION = "an SSH session goes over it"


def collect_management_ifaces(
    *,
    remote_addr: Optional[str] = None,
    local_addr: Optional[str] = None,
    ssh_client_env: Optional[str] = None,
    run=None,
) -> Dict[str, str]:
    """``{interface: why it is protected}``, cards under VLANs included.

    ``remote_addr`` is the caller of this request, ``local_addr`` the
    address of this server it connected to. Raises ``SafetyCheckError``
    when one of the questions cannot be answered.
    """
    tops: Dict[str, str] = {}

    here = collect_address_iface(local_addr, run) if local_addr else None
    if here:
        tops[here] = THIS_CONNECTION
    try:
        back = collect_route_iface(remote_addr, run)
        if back:
            tops.setdefault(back, THIS_CONNECTION)
    except SafetyCheckError:
        # The own address already told which card it is.
        if not here:
            raise
    ssh = collect_ssh_client_iface(ssh_client_env, run)
    if ssh:
        tops.setdefault(ssh, SSH_SESSION)
    for iface, why in sorted(collect_default_route_ifaces(run).items()):
        tops.setdefault(iface, why)
    tops.pop("lo", None)

    out = dict(tops)
    for top, why in tops.items():
        for lower in sorted(_resolve_underlying_ifaces(top) - {top}):
            out.setdefault(lower, f"{top} runs on it, and {why}")
    return out


def protected_iface(names: Iterable[str],
                    management: Dict[str, str]) -> Optional[str]:
    """The first of ``names`` that is protected, or None."""
    for name in names:
        name = str(name or "").strip().split("@", 1)[0]
        if name and name in management:
            return name
    return None


def script_errors(output, mark="✗"):
    """The error lines of dpdk_bind.sh as one text for people, or "". With
    ``mark`` "!" its warnings.

    The script writes them to its normal output, between the steps that it
    reports, and in colour."""
    found = []
    for line in re.sub(r"\x1b\[[0-9;]*m", "", output or "").splitlines():
        # Indented ones are kernel messages, which stay in the output.
        m = re.match(rf"\[{mark}\] (\S.*)", line.strip("\r"))
        if m and not m.group(1).endswith(":"):
            text = m.group(1).rstrip()
            found.append(text if text[-1] in ".!?" else text + ".")
    return " ".join(found)
