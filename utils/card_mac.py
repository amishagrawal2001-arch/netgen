"""Network cards that take only frames for their own MAC address.

Some smart cards do not let the server use another address (an AMD Pensando
card does so unless it is set up to trust the server). Linux sets the address
all the same, and only the kernel log tells. The device could send, but no
answer reached it: "ARP pending", no neighbor, and no reason. The driver also
asked the card again and again for as long as the device was there.
"""
import logging
import os
import re
import subprocess
import time
from typing import Set

logger = logging.getLogger(__name__)

SYS_NET = "/sys/class/net"
# Drivers that say so in the log only, with the text to look for.
SAYS_SO = {"ionic": "rx_filter add failed"}
# Whose cards look into VXLAN on its usual port, and drop it.
KEEPS_VXLAN = {"ionic"}
WAIT = 1.0
_known: Set[str] = set()        # the cards that refused one since the server started


def driver_of(card: str) -> str:
    try:
        return os.path.basename(os.readlink(f"{SYS_NET}/{card}/device/driver"))
    except OSError:
        return ""


def _kernel_log() -> str:
    """The end of it. The service has no right to run dmesg, but the journal
    has the same lines. Each one with its time, so that a new one differs."""
    for cmd in (["journalctl", "-k", "-q", "-n", "1000", "-o", "short-monotonic", "--no-pager"], ["dmesg"]):
        try:
            log = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=5).stdout
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug(f"[CARD MAC] {cmd[0]}: {exc}")
            continue
        if log:
            return log
    return ""


def takes_only_its_own(card: str) -> bool:
    return card in _known


def last_refusal(card: str, mac: str) -> str:
    """The last line of the kernel log in which the card refuses this address,
    "" for none. Only asked for drivers that are known to do so."""
    text = SAYS_SO.get(driver_of(card))
    if not text:
        return ""
    lines = [line for line in _kernel_log().splitlines()
             if text in line and mac.lower() in line.lower() and re.search(rf"\b{re.escape(card)}\b", line)]
    return lines[-1] if lines else ""


def refuses(card: str, mac: str, before: str) -> bool:
    """Has the card refused the address since `before`, which is what
    last_refusal() said before it was set? The driver needs a moment."""
    if driver_of(card) not in SAYS_SO:
        return False
    end = time.monotonic() + WAIT
    while True:
        now = last_refusal(card, mac)
        if now and now != before:
            _known.add(card)
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.1)
