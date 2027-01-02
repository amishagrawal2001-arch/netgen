"""Who has which MAC address: the gateway of a device, and the device itself.

Switches with EVPN answer ARP and neighbor discovery themselves, from what
they remember. After a device was replaced they give the MAC address of the
former one, until they hear from the new one. So a device says who it is when
it gets its address, and what it heard of its gateway is never kept for good.
"""
import ipaddress
import json
import logging
import socket
import struct
import subprocess
import threading
import time
from typing import List, Tuple

logger = logging.getLogger(__name__)

# At once, and again when a card that has just come up, or got another MTU,
# sends for sure.
ANNOUNCE_AFTER = (0.0, 3.0)
_ETH_P_ARP, _ETH_P_IPV6 = 0x0806, 0x86DD


def _ip(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["ip", *args], capture_output=True, text=True, timeout=5)


def find_gateway(gateway: str, interface: str) -> str:
    """Ask for the MAC address of the gateway, so that it is known when the
    first packet goes out. Returns it, or "". Never raises."""
    try:
        version = ipaddress.ip_address(str(gateway)).version
        family = f"-{version}"

        def entry() -> List[str]:
            return _ip(family, "neigh", "show", gateway, "dev", interface).stdout.split()

        # Entries of zebra can keep a ping from working. A permanent one, as
        # netgen made them before 0.5.450, stays wrong when the gateway gets
        # another MAC address.
        words = entry()
        if "zebra" in words or {"FAILED", "NOARP", "PERMANENT"} & set(words):
            _ip(family, "neigh", "del", gateway, "dev", interface)
            logger.info(f"[NEIGHBORS] Forgot the entry of {gateway} on {interface}: {' '.join(words)}")
            time.sleep(0.2)
        subprocess.run(["ping", family, "-c", "1", "-W", "1", gateway],
                       capture_output=True, text=True, timeout=3)
        words = entry()
        mac = words[words.index("lladdr") + 1] if "lladdr" in words else ""
        logger.info(f"[NEIGHBORS] Gateway {gateway} on {interface}: {mac or 'no answer'}")
        return mac
    except Exception as exc:  # noqa: BLE001 - the device works without it
        logger.warning(f"[NEIGHBORS] Could not ask for the gateway {gateway} on {interface}: {exc}")
        return ""


def _arp(mac: bytes, address: bytes) -> bytes:
    """An ARP announcement (RFC 5227): "who has my address", from itself."""
    return (b"\xff" * 6 + mac + struct.pack("!HHHBBH", _ETH_P_ARP, 1, 0x0800, 6, 4, 1)
            + mac + address + b"\0" * 6 + address).ljust(60, b"\0")


def _neighbor_advertisement(mac: bytes, address: bytes) -> bytes:
    """An unsolicited one (RFC 4861, 7.2.6) to all nodes, which replaces what
    they know."""
    everyone = bytes.fromhex("ff02" + "00" * 13 + "01")
    body = struct.pack("!BBHI", 136, 0, 0, 0x20000000) + address + b"\x02\x01" + mac
    total = sum(struct.unpack("!%dH" % ((40 + len(body)) // 2),
                              address + everyone + struct.pack("!II", len(body), 58) + body))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    body = body[:2] + struct.pack("!H", ~total & 0xFFFF) + body[4:]
    return (bytes.fromhex("333300000001") + mac + struct.pack("!HIHBB", _ETH_P_IPV6, 6 << 28, len(body), 58, 255)
            + address + everyone + body)


def _now(interface: str) -> Tuple[bytes, List[str]]:
    """The MAC address of the interface, and the addresses it has."""
    shown = json.loads(_ip("-j", "addr", "show", "dev", interface).stdout or "[]")[0]
    return bytes.fromhex(shown["address"].replace(":", "")), [
        str(ipaddress.ip_address(row["local"])) for row in shown.get("addr_info") or ()
        # not while IPv6 still checks whether somebody else has it, or when so
        if row.get("local") and not row.get("tentative") and not row.get("dadfailed")]


def _say(interface: str, wanted: List[str]) -> List[str]:
    # What the interface has at this moment: the device can be gone again, or
    # its address on a bridge, which has another MAC address.
    mac, has = _now(interface)
    told = [address for address in wanted if address in has]
    if told:
        with socket.socket(socket.AF_PACKET, socket.SOCK_RAW) as out:
            out.bind((interface, 0))
            for address in told:
                packed = ipaddress.ip_address(address).packed
                out.send(_arp(mac, packed) if len(packed) == 4 else _neighbor_advertisement(mac, packed))
    return told


def announce(interface: str, *addresses: str) -> threading.Thread:
    """Tell everybody in the network which MAC address these addresses have
    now. In the background: the caller does not wait. Never raises."""
    wanted = []
    for address in addresses:
        try:
            wanted.append(str(ipaddress.ip_address(str(address or "").split("/")[0].strip())))
        except ValueError:
            continue

    def tell() -> None:
        for pause in ANNOUNCE_AFTER:
            time.sleep(pause)
            try:
                told = _say(interface, wanted)
                logger.info(f"[NEIGHBORS] Announced {', '.join(told) or 'nothing'} on {interface}")
            except Exception as exc:  # noqa: BLE001 - the device works without it
                logger.warning(f"[NEIGHBORS] Could not announce {', '.join(wanted)} on {interface}: {exc}")

    thread = threading.Thread(target=tell, name=f"announce-{interface}", daemon=True)
    if wanted:
        thread.start()
    return thread
