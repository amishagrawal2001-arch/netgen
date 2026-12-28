"""What the card of a receiver says about a stream.

The loss of a stream says how many packets are missing, not where they went.
Often they reached the server: its card was too slow for them, or it kept them
all to itself. Then nobody has to search in the network.
"""
import subprocess
import threading
import time
from typing import Dict, Optional

from utils.udp_ports import RDMA

KEEP_SECS = 0.5         # one look for all streams of a port
STATISTICS = "/sys/class/net/{}/statistics/{}"
# Frames that the port got, and those that it had no room for
CAME = ("rx_packets_phy", "frames_rx_ok")
DROPPED = ("rx_discards_phy",)

_seen: Dict[str, tuple] = {}
_lock = threading.Lock()


def _of_linux(interface: str, name: str) -> Optional[int]:
    try:
        with open(STATISTICS.format(interface, name)) as f:
            return int(f.read())
    except (OSError, ValueError):
        return None


def _of_card(interface: str) -> Dict[str, int]:
    try:
        said = subprocess.run(["ethtool", "-S", interface], capture_output=True, text=True, timeout=2.0)
    except (OSError, subprocess.SubprocessError):
        return {}
    counts = {}
    for line in said.stdout.splitlines() if said.returncode == 0 else ():
        name, _, value = line.strip().partition(":")
        if name in CAME + DROPPED:
            try:
                counts[name] = int(value)
            except ValueError:
                pass
    return counts


def read(interface: str) -> Optional[Dict[str, int]]:
    """{"linux": packets that Linux got, "no_room": that came when Linux had no
    buffer, "came": that the port got, "dropped": that it dropped itself}. The
    last two only when the card counts them. None: Linux has no such port."""
    with _lock:
        when, counts = _seen.get(interface, (None, None))
        if when is not None and time.monotonic() - when < KEEP_SECS:
            return counts
        linux = _of_linux(interface, "rx_packets")
        counts = None
        if linux is not None:
            counts = {"linux": linux, "no_room": _of_linux(interface, "rx_missed_errors") or 0}
            card = _of_card(interface)
            for name, names in (("came", CAME), ("dropped", DROPPED)):
                known = [card[one] for one in names if one in card]
                if known:
                    counts[name] = known[0]
        _seen[interface] = time.monotonic(), counts
        return counts


class CardCounts:
    """The counts of a port since a stream began. ``rdma``: the packets go to
    the port of RDMA, see udp_ports."""

    def __init__(self, interface: str, rdma: bool = False):
        self.interface, self.first, self.rdma = interface, read(interface), rdma

    def since(self) -> Optional[Dict[str, int]]:
        now = read(self.interface) if self.first else None
        if not now or any(now.get(name, -1) < count for name, count in self.first.items()):
            return None         # no such port, or its counts began anew
        return {**{name: count - self.first[name] for name, count in now.items() if name in self.first},
                **({"rdma": True} if self.rdma else {})}


def explain(card: Optional[Dict[str, int]], port: str, sent: int, received: int) -> str:
    """Where packets of a stream got lost, when its receiver was the place.
    ``card``: CardCounts.since(), without "linux" when DPDK has the port."""
    card = card or {}
    came, linux = card.get("came") or 0, card.get("linux")
    lost = card.get("dropped", 0) + card.get("no_room", 0)
    if not received and card.get("rdma") and came >= max(10, sent / 10):
        return (f"The card of {port} counted {came:,} frames since the stream began, but netgen got "
                f"none.\nThe stream goes to UDP port {RDMA}, and a card with RDMA keeps such packets to "
                f"itself.\nThey reached the server, so the network is not the cause. To measure the "
                f"loss,\nsend to another UDP port.")
    if not received and linux is not None and came >= max(10, sent / 10) and linux < came / 100:
        return (f"The card of {port} counted {came:,} frames since the stream began, but gave "
                f"Linux {f'only {linux:,}' if linux else 'none'}.\nThey reached the server, so the "
                f"network is not the cause. The card may hang: switch off\nthe power of the "
                f"server for a minute. A restart alone does not always reset the card.")
    if lost > 0 and sent > received:
        return (f"The card of {port} had no room for {lost:,} frames since the stream began.\n"
                f"These are lost in the receiving server, not in the network.")
    return ""
