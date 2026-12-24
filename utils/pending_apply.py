"""``_needs_apply`` of a device in the client: it was changed here and the
server does not have that yet. As long as it is set, a reload from the server
leaves the device alone; without it the change is overwritten.

True is set by whatever changes the device. No Qt: also used by workers.
"""
from __future__ import annotations

import time

OSPF = "OSPF"               # only its OSPF was changed: Apply OSPF is enough
_APPLYING = "applying"      # a Device Apply sends what is here now


def ospf_edited(device: dict) -> None:
    if device.get("_needs_apply") is not True:
        device["_needs_apply"] = OSPF


def ospf_applied(device: dict) -> None:
    if device.get("_needs_apply") == OSPF:
        del device["_needs_apply"]


def apply_begins(device: dict) -> None:
    device["_needs_apply"] = _APPLYING


def apply_ended(device: dict, applied: bool) -> bool:
    """Whether the device was changed while its Apply was running. That
    change still has to be applied, so the mark stays."""
    changed = device.get("_needs_apply") not in (_APPLYING, None, False)
    if not applied:
        # All of it, also when only the OSPF was changed meanwhile.
        device["_needs_apply"] = True
    elif not changed:
        device["_applied_at"] = time.time()     # what was asked of the server earlier is outdated
        device["_needs_apply"] = False
    return changed
