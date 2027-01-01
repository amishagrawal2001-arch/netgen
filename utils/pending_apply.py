"""``_needs_apply`` of a device in the client: it was changed here and the
server does not have that yet. As long as it is set, a reload from the server
leaves the device alone; without it the change is overwritten.

True is set by whatever changes the device. When only protocols were changed it
names them, "BGP/ipv4 OSPF/ipv6": the Apply of that protocol is enough then.
A VXLAN tunnel is named by its VNI in place of a family: "VXLAN/5000".
No Qt: also used by workers.
"""
from __future__ import annotations

import time

BOTH = ("ipv4", "ipv6")
_APPLYING = "applying"      # a Device Apply sends what is here now


def _parts(device: dict) -> set:
    mark = device.get("_needs_apply")
    if not isinstance(mark, str) or mark == _APPLYING:
        return set()
    # A name alone, as in an older session, is both families
    return {part for name in mark.split()
            for part in ([name] if "/" in name else [f"{name}/{af}" for af in BOTH])}


def changed_families(before: dict, after: dict) -> tuple:
    """The address families whose part of a protocol's config is different.
    "area_id" is for the families without an "area_id_ipv4" of their own."""
    keys = {key for key in {*before, *after} if before.get(key) != after.get(key)}
    return tuple(af for af in BOTH if any(
        af in key or not any(other in key for other in BOTH) and f"{key}_{af}" not in after
        for key in keys))


def edited(device: dict, protocol: str, families=BOTH) -> None:
    device["_edits"] = edits(device) + 1
    if device.get("_needs_apply") is not True:
        device["_needs_apply"] = " ".join(sorted(
            _parts(device) | {f"{protocol}/{af}" for af in families or BOTH}))


def waits(device: dict, protocol: str, family) -> bool:
    """Whether this part was edited here and its server does not have it yet,
    also while an Apply of it runs."""
    mark = device.get("_needs_apply")
    return mark is True or mark == _APPLYING or f"{protocol}/{family}" in _parts(device)


def edits(device: dict) -> int:
    """Grows with every edit: an Apply sees if there was one while it ran."""
    return device.get("_edits") or 0


def applied(device: dict, protocol: str, families=BOTH) -> None:
    """The server has these address families of `protocol` as they are here."""
    device["_applied_at"] = time.time()         # as in apply_ended()
    before = _parts(device)
    left = before - {f"{protocol}/{af}" for af in families}
    if left:
        device["_needs_apply"] = " ".join(sorted(left))
    elif before:
        del device["_needs_apply"]


def ospf_edited(device: dict, families=BOTH) -> None:
    edited(device, "OSPF", families)


def ospf_applied(device: dict, families=BOTH) -> None:
    applied(device, "OSPF", families)


def apply_begins(device: dict) -> None:
    device["_needs_apply"] = _APPLYING


def apply_ended(device: dict, applied: bool) -> bool:
    """Whether the device was changed while its Apply was running. That
    change still has to be applied, so the mark stays."""
    changed = device.get("_needs_apply") not in (_APPLYING, None, False)
    if applied:
        device["_applied_at"] = time.time()     # what was asked of the server earlier is outdated
        if not changed:
            device["_needs_apply"] = False
    else:
        # All of it, also when only the OSPF was changed meanwhile.
        device["_needs_apply"] = True
    return changed
