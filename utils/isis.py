#!/usr/bin/env python3
"""
ISIS (Intermediate System to Intermediate System) utility functions for OSTG.
Handles ISIS configuration, status monitoring, and neighbor management.
"""

import logging
import json
import re
import threading
import subprocess
from contextlib import contextmanager
from typing import Dict, List, Any, Optional, Tuple
from datetime import datetime, timezone

from utils.docker_outage import docker_reason
from utils.isis_net import validate_isis_net
from utils.isis_net import compose_isis_net, is_short_area_form, system_id_from_net
from utils.isis_own_vlan import is_vlan_interface, own_frames_only
from utils.vlan_names import vlan_interface


# v0.5.417 (audit stream-FF3): vtysh returns exit-code 0 even when
# the output contains error markers like `% Unknown command` or
# `% Malformed`. Pre-fix every ISIS vtysh call trusted the exit code
# alone → silent rejections were logged as success. Same marker set
# as v0.5.403 T2 (bgp.py) and v0.5.416 EE2 (ospf.py).
_VTYSH_ERROR_MARKERS = (
    "% Unknown command",
    "% Malformed",
    "% Configuration failed",
    "% Invalid",
    "% Ambiguous command",
    "% Incomplete command",
    "% Command incomplete",
)


def _vtysh_output_has_error(output: str) -> bool:
    if not output:
        return False
    for _line in output.splitlines():
        _stripped = _line.strip()
        if not _stripped.startswith("%"):
            continue
        for _marker in _VTYSH_ERROR_MARKERS:
            if _marker in _stripped:
                return True
    return False


# v0.5.428: why the last configure / start / stop on this thread failed, so
# a route can put it in its JSON error. The functions keep their bool
# result; thread-local because Flask serves requests on threads.
_ISIS_LAST_ERROR = threading.local()


def _note_isis_error(reason: Any) -> None:
    _ISIS_LAST_ERROR.reason = docker_reason(reason)


def pop_isis_error() -> str:
    """Reason of the last failed call on this thread, "" if none."""
    reason = getattr(_ISIS_LAST_ERROR, "reason", "")
    _ISIS_LAST_ERROR.reason = ""
    return reason


def _vtysh_first_error(output: str) -> str:
    """The first "% ..." line of vtysh output that marks an error."""
    for line in (output or "").splitlines():
        if _vtysh_output_has_error(line):
            return line.strip()
    return ""


# v0.5.417 (audit stream-FF8): per-device lock so concurrent
# Apply/Start/Stop clicks on the same device don't step on each
# other's `configure terminal` state. Mirrors v0.5.383 X1 (BGP) and
# v0.5.416 EE11 (OSPF).
_ISIS_DEVICE_LOCKS: Dict[str, threading.Lock] = {}
_ISIS_DEVICE_LOCKS_GUARD = threading.Lock()


class _NullLock:
    def __enter__(self):
        return self
    def __exit__(self, *_):
        return False


def _isis_device_lock(device_id: Optional[str]):
    if not device_id:
        return _NullLock()
    with _ISIS_DEVICE_LOCKS_GUARD:
        _lk = _ISIS_DEVICE_LOCKS.get(device_id)
        if _lk is None:
            _lk = threading.Lock()
            _ISIS_DEVICE_LOCKS[device_id] = _lk
    return _lk


# v0.5.428: how often IS-IS was deleted, per device. Device Start,
# Device Apply and Apply IS-IS take a config first and run it seconds
# later. They note the count before they take it; when it has moved, the
# config was deleted meanwhile and must not come back.
_ISIS_REMOVALS: Dict[str, int] = {}


def isis_removal_count(device_id: Optional[str]) -> int:
    return _ISIS_REMOVALS.get(device_id or "", 0)


def note_isis_removed(device_id: str) -> None:
    """Count a Delete that has no device row to clear."""
    with _isis_device_lock(device_id):
        _ISIS_REMOVALS[device_id] = isis_removal_count(device_id) + 1


@contextmanager
def isis_unless_removed(device_id: Optional[str], removals: Optional[int]):
    """Hold the device's IS-IS lock; yields False when IS-IS was deleted
    since ``removals`` was read (None: do not check)."""
    with _isis_device_lock(device_id):
        yield removals is None or isis_removal_count(device_id) == removals


# v0.5.428: a request may take seconds before it gets to IS-IS: it waits
# for isisd or creates the container, without the lock. One that came in
# later and got through meanwhile has to stay. So requests are numbered
# when they come in, and one that a later one overtook is skipped:
#   config   Apply: by a later config or Stop. Not by a Start, which
#            brings none for the row.
#   start    as config
#   stop     by a later config or Start
#   restore  Device Start with the row's config: by all three, and by any
#            config since it came in ("config_at")
#   row      storing the config of an Apply: by a later config only
_ISIS_REQUESTS: Dict[str, int] = {}     # last number given out
_ISIS_REQUESTS_DONE: Dict[Tuple[str, str], int] = {}    # last that got through, by kind
_ISIS_OVERTAKEN_BY = {
    "config": ("config", "stop"),
    "start": ("config", "stop"),
    "stop": ("config", "start"),
    "restore": ("config_at", "stop", "start"),
    "row": ("config",),
}

_ISIS_NO_FAMILY = "IS-IS was stopped, no address family is left: "


def isis_request_number(device_id: Optional[str]) -> int:
    with _ISIS_DEVICE_LOCKS_GUARD:
        number = _ISIS_REQUESTS.get(device_id or "", 0) + 1
        _ISIS_REQUESTS[device_id or ""] = number
    return number


def isis_request_outdated(device_id: Optional[str], request: Optional[int], kind: str = "config") -> bool:
    """Did a later request that counts for this ``kind`` get through?"""
    return request is not None and any(
        request < _ISIS_REQUESTS_DONE.get((device_id or "", by), 0) for by in _ISIS_OVERTAKEN_BY[kind])


def _isis_request_done(device_id: Optional[str], ok: bool, request: Optional[int], kind: str) -> bool:
    """Under the lock, with the result of the request; returns it. An
    Apply that leaves no address family is an error, but it got through."""
    if ok or getattr(_ISIS_LAST_ERROR, "reason", "").startswith(_ISIS_NO_FAMILY):
        device_id = device_id or ""
        _ISIS_REQUESTS_DONE[device_id, kind] = request or isis_request_number(device_id)
        if kind == "config":
            _ISIS_REQUESTS_DONE[device_id, "config_at"] = isis_request_number(device_id)
    return ok


class IsisVrfProbeError(RuntimeError):
    """Raised by _isis_vrf_suffix when a VRF name is registered for a
    device but the kernel probe fails — pre-v0.5.417, the code
    silently dropped the VRF and wrote to the default routing
    instance, causing silent misconfig (hellos go out the default
    table, per-VRF iface never sees them, adjacencies stay Down).
    Callers should catch and abort the operation with a clear error
    to the operator."""


def _isis_vrf_suffix(device_id: Optional[str]) -> str:
    """Return ' vrf <name>' if this device has been provisioned with a
    Linux VRF, else ''.

    Used on the top-level `router isis CORE` block so isisd's RIB and
    neighbor state for this device land in the device's VRF table.
    The per-interface `ip router isis CORE` references just bind the
    iface to the named instance and don't carry a VRF keyword.

    v0.5.417 (audit stream-FF2): fail-CLOSED on probe failure. Pre-
    fix a subprocess hang OR a non-zero return code silently dropped
    the VRF suffix, so `router isis CORE` landed in the DEFAULT
    routing instance — isisd sent hellos out the default table,
    per-VRF interface never saw them, neighbors stayed Down. Same
    class as v0.5.403 BGP T1 and v0.5.416 OSPF EE1.

    New behavior: (a) 5s timeout on the `ip link show` probe;
    (b) if a VRF name IS registered for this device but the probe
    fails (timeout, non-zero rc, exception), RAISE
    `IsisVrfProbeError` so callers fail loudly instead of writing
    config into the wrong routing instance. (c) if no VRF name is
    registered at all (legacy single-device deployment), return
    "" — that's the intended non-VRF path.
    """
    if not device_id:
        return ""
    try:
        from utils.frr_docker import FRRDockerManager
        vrf_name = FRRDockerManager().vrf_name_for_device(device_id)
    except Exception as _exc_reg:
        # Registry lookup itself failed — legacy pre-VRF layout.
        logging.debug(f"[ISIS VRF] registry lookup failed for {device_id}: {_exc_reg}")
        return ""
    if not vrf_name:
        return ""
    try:
        check = subprocess.run(
            ["ip", "-o", "link", "show", vrf_name],
            capture_output=True, text=True, timeout=5,
        )
    except Exception as _exc:
        logging.error(f"[ISIS VRF] `ip link show {vrf_name}` of device {device_id} failed: "
                      f"{type(_exc).__name__}: {_exc}")
        if isinstance(_exc, subprocess.TimeoutExpired):
            raise IsisVrfProbeError("the server took too long to look for the device's VRF") from _exc
        raise IsisVrfProbeError(f"could not look for the device's VRF: {_exc}") from _exc
    if check.returncode != 0 or not (check.stdout or "").strip():
        logging.error(f"[ISIS VRF] {vrf_name} was registered for device {device_id}, but `ip link show` "
                      f"gave rc={check.returncode}, stdout={(check.stdout or '')!r}, "
                      f"stderr={(check.stderr or '')!r}; not using the default VRF instead")
        from utils.frr_docker import missing_vrf_reason
        raise IsisVrfProbeError(missing_vrf_reason(device_id))
    return f" vrf {vrf_name}"


class IsisNetError(ValueError):
    """v0.5.417 (audit stream-FF5 + FF9): raised when an operator-
    supplied NET is missing or invalid. Pre-fix the code silently
    fell back to the hardcoded 49.0001.0000.0000.0001.00 default in
    FOUR places → two devices in the same lab ended up with the SAME
    system-id in the SAME area, corrupting the LSDB. Callers should
    catch and surface the reason to the operator."""


def _resolve_isis_net(area_id: Any, *, device_id: Optional[str] = None,
                      system_id: Any = None) -> str:
    """v0.5.417 (audit stream-FF5 + FF9): single choke point that
    validates the operator-supplied NET before we hand it to vtysh.

    - Empty / None NET → `IsisNetError` (no hardcoded fallback).
    - Malformed NET → `IsisNetError` with the validator's reason.
    - Valid NET → returned stripped.

    v0.5.428: the System ID now reaches FRR. A valid full NET in
    `area_id` is still used as-is (never rewritten). A short
    ``AFI.Area`` (e.g. ``49.0001``) plus a valid ``xxxx.xxxx.xxxx``
    `system_id` is composed into ``<area>.<system_id>.00``. A short
    area without a valid System ID → `IsisNetError` naming both.

    The device_id is included in the exception message for triage.
    """
    _raw = "" if area_id is None else str(area_id).strip()
    if not _raw:
        raise IsisNetError(
            f"ISIS NET is empty for device {device_id or '<unknown>'}. "
            f"v0.5.417 (FF5) no longer falls back to the shared "
            f"`49.0001.0000.0000.0001.00` default — configure a unique "
            f"NET per device before starting ISIS."
        )
    _reason = validate_isis_net(_raw)
    if _reason and is_short_area_form(_raw) and validate_isis_net(
        _raw, allow_short_area=True,
    ) is None:
        # v0.5.428: short AFI.Area — build the NET from the System ID.
        _sid = "" if system_id is None else str(system_id).strip()
        _composed = compose_isis_net(_raw, _sid)
        if _composed:
            return _composed
        raise IsisNetError(
            f"ISIS NET {_raw!r} for device {device_id or '<unknown>'} is "
            f"invalid: {_reason}. It is a short AFI.Area, so a valid "
            f"System ID (xxxx.xxxx.xxxx) is needed to build the NET, but "
            f"system_id is {_sid!r}. Supply a full NET "
            f"(e.g. {_raw}.1921.6800.1001.00) or a valid System ID."
        )
    if _reason:
        raise IsisNetError(
            f"ISIS NET {_raw!r} for device {device_id or '<unknown>'} is "
            f"invalid: {_reason}."
        )
    return _raw


def _isis_running_nets(running_config: Any, router_line: str) -> List[str]:
    """v0.5.428: NETs configured under ``router_line`` (for example
    ``router isis CORE`` or ``router isis CORE vrf X``) in
    ``show running-config`` output. Other instances are ignored."""
    if isinstance(running_config, bytes):
        running_config = running_config.decode("utf-8", "replace")
    if not isinstance(running_config, str):
        return []
    want = " ".join(router_line.split())
    nets: List[str] = []
    in_block = False
    for raw in running_config.splitlines():
        if not raw.strip():
            continue
        if not raw[:1].isspace():
            # Top-level line: a new block, or `exit` / `!` closing one.
            in_block = " ".join(raw.split()) == want
            continue
        parts = raw.split()
        if in_block and len(parts) == 2 and parts[0] == "net":
            nets.append(parts[1])
    return nets


def _isis_stale_net_lines(old_nets: Any, new_net: str) -> List[str]:
    """v0.5.428: ``no net <old>`` for every configured NET that is not
    ``new_net`` (compared as bare hex, so dot grouping / case do not
    matter). Emitted before ``net <new>`` so a changed NET replaces
    the running one instead of being added next to it."""
    def _key(n: Any) -> str:
        return str(n).strip().replace(".", "").lower()

    new_key = _key(new_net)
    out: List[str] = []
    seen = set()
    for net in old_nets or ():
        if not isinstance(net, str) or validate_isis_net(net.strip()) is not None:
            continue
        key = _key(net)
        if key == new_key or key in seen:
            continue
        seen.add(key)
        out.append(f"no net {net.strip()}")
    return out


# A name vtysh takes as one `interface <name>` token and Linux accepts
# (IFNAMSIZ leaves 15 characters).
_ISIS_IFNAME = r"[A-Za-z0-9_][A-Za-z0-9_.:@-]{0,14}"
_ISIS_IFNAME_RE = re.compile(_ISIS_IFNAME)
_ISIS_IFACE_HEADER_RE = re.compile(rf"interface {_ISIS_IFNAME}( vrf {_ISIS_IFNAME})?")


def normalize_isis_interface(value: Any) -> str:
    """v0.5.428: Linux interface name out of a UI label, or "".

    Same rules as ``normalize_iface`` in /api/device/isis/configure
    ("TG 0 - ngt0", "TG 0 - Port: ens4np0" and "Port: x" give the last
    part), plus the ``vlan20@parent`` form `ip link` prints. Returns ""
    for anything that is not a plausible interface name, so a label can
    never reach vtysh: `interface TG 0 - ngt0` is an unknown command
    there and every following line then runs in the wrong context.
    ``vlan0`` is not a name either, it is a mangled "untagged".
    """
    name = str(value or "").strip().strip('"').rstrip(",").strip('"')
    if " - " in name:
        name = name.split(" - ", 1)[-1].strip()
    if ":" in name:
        name = name.rsplit(":", 1)[-1].strip()
    parts = name.split()
    name = parts[-1].split("@", 1)[0] if parts else ""
    if not _ISIS_IFNAME_RE.fullmatch(name) or not re.search("[A-Za-z]", name):
        return ""
    return "" if name == "vlan0" else name


def _isis_vlan_interface(device_data: Any) -> str:
    """v0.5.428: the device's VLAN interface, "" when untagged. The
    `vlan` column is INTEGER, but rows also reach us with "0", "" or
    None; none of them may become ``vlan0``."""
    if not device_data:
        return ""
    try:
        vlan = int(str(device_data.get("vlan") or 0).strip() or 0)
    except ValueError:
        return ""
    if vlan <= 0:
        return ""
    return vlan_interface(vlan, device_data.get("interface"))


def _isis_config_dict(raw: Any) -> Dict[str, Any]:
    """isis_config as a dict; it may be a (double-encoded) JSON string."""
    for _ in range(2):
        if not isinstance(raw, str):
            break
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def isis_config_or_stored(raw: Any, device_data: Any) -> Dict[str, Any]:
    """v0.5.428: the given isis_config, or a copy of the stored one when
    it holds nothing but internal markers. After a Delete the client
    sends ``{"_marked_for_removal": true}``: truthy, but no config."""
    config = _isis_config_dict(raw)
    if any(v not in (None, "") for k, v in config.items() if not str(k).startswith("_")):
        return config
    row = device_data or {}
    return dict(_isis_config_dict(row.get("isis_config")) or _isis_config_dict(row.get("is_is_config")))


def is_isis_removal_request(raw: Any) -> bool:
    """v0.5.428: True for the config the client sends after a Delete
    (``{"_marked_for_removal": true}``): IS-IS is to go, not to pause."""
    return bool(_isis_config_dict(raw).get("_marked_for_removal"))


def _is_isis_label(protocol: Any) -> bool:
    return str(protocol).upper() in ("ISIS", "IS-IS")


def protocol_list(raw: Any) -> List[str]:
    """v0.5.428: the protocols of a device row as a list. Older rows may
    hold a (double-encoded) JSON string or "BGP,IS-IS"."""
    for _ in range(2):
        if not isinstance(raw, str):
            break
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = raw.split(",")
    if not isinstance(raw, (list, tuple, dict)):
        return []
    return [str(p).strip() for p in raw if str(p).strip()]


_ISIS_FORGET_FAILED = ("IS-IS was stopped, but its saved configuration could not be deleted; "
                       "starting the device would bring it back")


def row_has_isis(row: Dict[str, Any]) -> bool:
    """v0.5.428: a config or the label; the monitor polls no other rows."""
    return bool(_isis_config_dict(row.get("isis_config")) or _isis_config_dict(row.get("is_is_config"))
                or any(_is_isis_label(p) for p in protocol_list(row.get("protocols"))))


ISIS_STATUS_DOWN = {
    "isis_running": False, "isis_established": False, "isis_state": "Down",
    "isis_neighbors": None, "isis_areas": None, "isis_system_id": None,
    "isis_net": None, "isis_uptime": None,
}


def _isis_route_pool_keys(device_db: Any, device_id: str, area_id: Any = None) -> Dict[str, List[str]]:
    """v0.5.428: the route pools attached to a device's IS-IS, by key.

    device_route_pools keeps the BGP neighbors and OSPF areas in the same
    column. IS-IS uses "<area>", "<area>:IPv4" and "<area>:IPv6"; a NET
    there is IS-IS as well (one the device used before), since neither an
    address nor an OSPF area is long enough for one."""
    found = {}
    for key, names in device_db.get_device_route_pools(device_id).items():
        base = re.sub(r":IPv[46]$", "", key)
        if base == area_id or validate_isis_net(base) is None:
            found[key] = names
    return found


def forget_isis_route_pools(device_db: Any, device_id: str, area_id: Any = None) -> bool:
    """v0.5.428: drop the route pools attached to a device's IS-IS."""
    ok = True
    for key in _isis_route_pool_keys(device_db, device_id, area_id):
        ok = device_db.remove_device_route_pools(device_id, key) and ok
    return ok


def attached_isis_route_pools(device_db: Any, device_id: str, area_id: Any = None) -> Dict[str, List[str]]:
    """v0.5.428: the same as a config has them, {"IPv4": [..], "IPv6":
    [..]}; {} when there are none. The key without a family is IPv4."""
    pools: Dict[str, List[str]] = {}
    for key, names in _isis_route_pool_keys(device_db, device_id, area_id).items():
        known = pools.setdefault("IPv6" if key.endswith(":IPv6") else "IPv4", [])
        known.extend(name for name in names if name not in known)
    return {af: names for af, names in pools.items() if names}


def with_attached_route_pools(device_db: Any, device_id: str, isis_config: Dict[str, Any]) -> Dict[str, Any]:
    """v0.5.428: the config, with the attached route pools when it says
    nothing about any. Older servers stored it without them; the client
    reads that back and sends it. Detach sends empty lists."""
    if "route_pools" in isis_config:
        return isis_config
    pools = attached_isis_route_pools(device_db, device_id, isis_config.get("area_id"))
    return {**isis_config, "route_pools": pools} if pools else isis_config


def _forget_isis_config_locked(device_db: Any, device_id: str) -> bool:
    """v0.5.428: drop the stored IS-IS config of a device, after a Delete.

    Delete used to clean FRR only. The row kept ``isis_config``, and
    /api/device/start (Start on the Devices tab, and then also every BGP
    Apply) configures whatever the row holds: the deleted IS-IS came back.
    Stop keeps the config on purpose; Start needs it. False when the row
    could not be read or updated."""
    try:
        row = device_db.get_device(device_id, strict=True)
    except Exception:
        return False
    if not row:
        return True     # the device was deleted meanwhile
    if not forget_isis_route_pools(device_db, device_id, _isis_config_dict(row.get("isis_config")).get("area_id")):
        return False
    protocols = row.get("protocols")
    update = {"isis_config": {}, **ISIS_STATUS_DOWN}
    if isinstance(protocols, dict):
        update["protocols"] = {k: v for k, v in protocols.items() if not _is_isis_label(k)}
    else:
        update["protocols"] = [p for p in protocol_list(protocols) if not _is_isis_label(p)]
    return bool(device_db.update_device(device_id, update))


def remove_isis(device_db: Any, device_id: str, device_name: str = None,
                container_id: str = None, isis_config: Any = None) -> bool:
    """v0.5.428: Delete: take IS-IS out of FRR and out of the device row.

    Both under one hold of the lock, and counted before it is released:
    a Device Start or Apply that already holds a copy of the config runs
    either before (and is torn down here) or after (and sees the count)."""
    with _isis_device_lock(device_id):
        _note_isis_error("")
        if not _stop_isis_neighbor_locked(device_id, device_name, container_id, isis_config):
            return False
        if not _forget_isis_config_locked(device_db, device_id):
            logger.error(f"[ISIS] {_ISIS_FORGET_FAILED} (device {device_id})")
            _note_isis_error(_ISIS_FORGET_FAILED)
            return False
        _ISIS_REMOVALS[device_id] = isis_removal_count(device_id) + 1
        return True


def _request_drops_isis(request: Dict[str, Any]) -> bool:
    """v0.5.428: True when a Device Apply request says the device has no
    IS-IS: both keys are there, without a config or the label. One that
    leaves a key out does not say so."""
    return ("isis_config" in request and str(request["isis_config"] or "{}").strip() == "{}"
            and request.get("protocols") is not None
            and not any(_is_isis_label(p) for p in protocol_list(request["protocols"])))


def drop_unticked_isis(device_db: Any, device_id: str, device_name: str,
                       request: Dict[str, Any]) -> Tuple[bool, str]:
    """v0.5.428: Device Apply: remove the IS-IS of the row when the request
    drops it (unticked in Edit Device). Apply used to empty the row only;
    FRR ran on with an IS-IS that no client could see any more.

    Returns (keep, error). ``keep``: the row must go on holding its IS-IS,
    since the request says nothing about it or, with an ``error``, since
    the removal failed."""
    config = request.get("isis_config")
    if is_isis_removal_request(config):
        return True, ""     # its own Apply removes it; until then the row stays
    if _isis_config_dict(config):
        return False, ""
    drops = _request_drops_isis(request)
    try:
        row = device_db.get_device(device_id, strict=True)
    except Exception as exc:
        return True, str(exc) if drops else ""
    if not row or not row_has_isis(row):
        return False, ""
    if not drops:
        return True, ""
    if remove_isis(device_db, device_id, device_name):
        return False, ""
    return True, pop_isis_error() or "see the server log"


def store_started_isis(device_db: Any, device_id: str, isis_config: Dict[str, Any],
                       removals: Optional[int]) -> None:
    """v0.5.428: Start on an IS-IS that was added but never applied. The
    monitor and Device Start know only what the row holds, so give it the
    config and the label if it has none; a stored config stays."""
    with isis_unless_removed(device_id, removals) as wanted:
        row = device_db.get_device(device_id) if wanted else None
        if not row:
            return
        update: Dict[str, Any] = {}
        if not _isis_config_dict(row.get("isis_config")):
            net = _resolve_isis_net(isis_config.get("area_id"), device_id=device_id,
                                    system_id=isis_config.get("system_id"))
            update["isis_config"] = dict(isis_config, area_id=net, system_id=system_id_from_net(net))
        protocols = protocol_list(row.get("protocols"))
        if not any(_is_isis_label(p) for p in protocols):
            update["protocols"] = protocols + ["IS-IS"]
        if update:
            device_db.update_device(device_id, update)


def keep_stored_isis(update: Dict[str, Any], row: Any) -> None:
    """v0.5.428: make a row update leave IS-IS as the row has it now."""
    update.pop("isis_config", None)
    if "protocols" in update:
        stored = protocol_list((row or {}).get("protocols"))
        update["protocols"] = ([p for p in protocol_list(update["protocols"]) if not _is_isis_label(p)]
                               + [p for p in stored if _is_isis_label(p)])


def resolve_isis_interface(isis_config: Any, device_data: Any, request_interface: Any = None,
                           *, use_stored: bool = True) -> str:
    """v0.5.428: the interface IS-IS runs on; one rule for configure,
    start and stop: ``vlan<N>`` for a tagged device (the port in the
    label is only its parent), else the configured interface. When the
    given config has no usable one, try the stored config, the request's
    top-level ``interface`` and the device's own. "" when nothing is
    usable. Configure passes ``use_stored=False``: it replaces the
    stored config, which may still name a port the device has left.
    An untagged device has left the VLAN that a config names."""
    vlan_if = _isis_vlan_interface(device_data)
    if vlan_if:
        return vlan_if
    untagged = bool(device_data)
    device_data = device_data or {}
    stored = _isis_config_dict(device_data.get("isis_config")) if use_stored else {}
    for source, raw in (
        ("isis_config", _isis_config_dict(isis_config).get("interface")),
        ("stored isis_config", stored.get("interface")),
        ("request", request_interface),
        ("device", device_data.get("interface")),
    ):
        name = normalize_isis_interface(raw)
        if untagged and "isis_config" in source and re.match(r"vlan\d+(-|$)", name):
            continue
        if name:
            return name
        if raw:
            logger.warning(f"[ISIS] Skipping {source} interface {raw!r}: not an interface name")
    return ""


def _isis_running_interfaces(running_config: Any) -> Optional[List[str]]:
    """v0.5.428: the ``interface ...`` header of every interface that
    runs ``ip router isis CORE`` / ``ipv6 router isis CORE`` in ``show
    running-config`` output, exactly as FRR prints it (with ``vrf X`` if
    there is one). None when the text is not a running config."""
    if isinstance(running_config, bytes):
        running_config = running_config.decode("utf-8", "replace")
    if not isinstance(running_config, str) or not re.search(
        r"(?m)^(Current configuration:|frr version |interface |router )", running_config,
    ):
        return None
    headers: List[str] = []
    header = ""
    for raw in running_config.splitlines():
        if not raw.strip():
            continue
        line = " ".join(raw.split())
        if not raw[:1].isspace():
            # Top-level line: a new block, or `exit` / `!` closing one.
            header = line if line.startswith("interface ") else ""
        elif header and header not in headers and line in (
            "ip router isis CORE", "ipv6 router isis CORE",
        ):
            if _ISIS_IFACE_HEADER_RE.fullmatch(header):
                headers.append(header)
            else:
                logger.warning(f"[ISIS] Skipping {header!r}: not an interface name")
                header = ""
    return headers


def _is_dhcp_client(device_data: Any) -> bool:
    return str((device_data or {}).get("dhcp_mode") or "").lower() == "client"


def _is_dhcpv6_client(device_data: Any) -> bool:
    return (_is_dhcp_client(device_data)
            and bool(_isis_config_dict(device_data.get("dhcp_config")).get("ipv6_enabled")))


def _isis_families_off(isis_config: Dict[str, Any], device_data: Any) -> List[str]:
    """v0.5.428: the families ("ip", "ipv6") the operator switched off:
    Delete on one of the two rows in the IS-IS tab sets ``ipv4_enabled``
    or ``ipv6_enabled`` to False. An absent flag means on.

    Add Device sets the flags from the static addresses. A DHCP client
    has none, so both are False there without anyone switching IS-IS
    off; they count as absent."""
    off = [af for af, flag in (("ip", "ipv4_enabled"), ("ipv6", "ipv6_enabled"))
           if isis_config.get(flag) is False]
    return [] if len(off) == 2 and _is_dhcp_client(device_data) else off


def isis_families(isis_config: Dict[str, Any], device_data: Any,
                  ipv4: Optional[str] = None, ipv6: Optional[str] = None) -> Tuple[bool, bool]:
    """v0.5.428: (IPv4, IPv6): does IS-IS run on that family? One rule
    for configure, start and the start route: it has an address (a DHCP
    client gets it later; Device Apply clears it) and is not switched
    off. FRR takes the line without one."""
    row = device_data or {}
    off = _isis_families_off(isis_config, row)
    return (
        bool((ipv4 or "").strip() or row.get("ipv4_address") or _is_dhcp_client(row)) and "ip" not in off,
        bool((ipv6 or "").strip() or row.get("ipv6_address") or _is_dhcpv6_client(row)) and "ipv6" not in off,
    )


def isis_family_lines(isis_config: Dict[str, Any], device_data: Any,
                      enable_ipv4: bool, enable_ipv6: bool) -> List[str]:
    """v0.5.428: the ``ip`` / ``ipv6 router isis`` lines of an interface.
    The ``no`` ones come last: FRR drops the interface's isis block with
    its last family, which resets the adjacency of the other one."""
    lines = [f" {af} router isis CORE" for af, on in (("ip", enable_ipv4), ("ipv6", enable_ipv6)) if on]
    return lines + [f" no {af} router isis CORE" for af in _isis_families_off(isis_config, device_data)]


def isis_family_is_off(af_type: Any, isis_config: Dict[str, Any], device_data: Any) -> bool:
    """v0.5.428: _isis_families_off for a route pool type, "IPv4" or "IPv6"."""
    return ("ipv6" if af_type == "IPv6" else "ip") in _isis_families_off(isis_config, device_data)


def isis_active_route_pools(isis_config: Dict[str, Any], device_data: Any) -> Any:
    """v0.5.428: the config's route pools, {"IPv4": [..], "IPv6": [..]} or
    the old plain list (IPv4), emptied for a family that is switched off.
    The config itself keeps them for when it is switched on again."""
    pools = isis_config.get("route_pools", [])
    if isinstance(pools, dict):
        return {af: [] if isis_family_is_off(af, isis_config, device_data) else names
                for af, names in pools.items()}
    return [] if isis_family_is_off("IPv4", isis_config, device_data) else pools


def _isis_no_redistribute_lines(isis_config: Dict[str, Any], device_data: Any) -> List[str]:
    """v0.5.428: router lines that stop the route pools of a family that
    is switched off. FRR puts them into the LSP even when no interface
    runs the family; the ``no`` is silent when there are none."""
    return [f" no redistribute {'ipv6' if af == 'ipv6' else 'ipv4'} static level-2"
            for af in _isis_families_off(isis_config, device_data)]


def _stop_isis_without_family(device_id: str, device_name: str, isis_config: Dict[str, Any],
                              device_data: Any) -> None:
    """v0.5.428: no family is left. FRR would take the router and reject
    the interface lines, so take IS-IS out instead and note why."""
    if not device_data:
        _note_isis_error("could not read the device's addresses")
        return
    off = _isis_families_off(isis_config, device_data)
    if _stop_isis_neighbor_locked(device_id, device_name, None, isis_config):
        _note_isis_error(_ISIS_NO_FAMILY + ", ".join(
            f"{name} " + ("is switched off for IS-IS" if af in off else "has no address")
            for af, name in (("ip", "IPv4"), ("ipv6", "IPv6"))))


def _isis_loopback_lines(isis_config: Dict[str, Any], device_data: Any) -> List[str]:
    """v0.5.428: vtysh lines that put IS-IS on ``lo``, for the loopback
    IPs the device has, and take a family off that is switched off; []
    when there is nothing to do. Shared by configure and start: stop
    takes IS-IS off ``lo``, so start has to put it back."""
    if not device_data:
        return []
    ipv4 = str(device_data.get("loopback_ipv4") or "").strip().split("/")[0]
    ipv6 = str(device_data.get("loopback_ipv6") or "").strip().split("/")[0]
    off = _isis_families_off(isis_config, device_data)
    lines: List[str] = []
    if ipv4:
        lines.append(f" ip address {ipv4}/32")
    if ipv6:
        lines.append(f" ipv6 address {ipv6}/128")
    lines += isis_family_lines(isis_config, device_data,
                               bool(ipv4) and "ip" not in off, bool(ipv6) and "ipv6" not in off)
    return ["interface lo", *lines, "exit"] if lines else []


# FRR tells its neighbors about a change at most every 30 s: route pools that
# were announced or withdrawn came that late.
LSP_AT_ONCE = "lsp-gen-interval 2"


def isis_network_line(isis_config: Dict[str, Any]) -> str:
    """Point-to-point, as always, unless "broadcast" was chosen: a router whose
    interface is a LAN ignores the hellos of a point-to-point one."""
    return (" no isis network point-to-point" if isis_config.get("network_type") == "broadcast"
            else " isis network point-to-point")


def _isis_interface_timer_lines(
    isis_config: Dict[str, Any],
    *,
    circuit_type: Optional[str] = None,
) -> List[str]:
    """v0.5.417 (audit stream-FF1): emit the per-interface ISIS timer
    and metric lines the operator picked in the UI. Pre-fix these
    fields were saved to the DB and displayed back but NEVER made it
    onto the router — a textbook silent-misconfig bug.

    - `hello_interval` → `isis hello-interval <N>` (seconds)
    - `hello_multiplier` → `isis hello-multiplier <N>` (dead = hello × mult)
    - `metric` → `isis metric <N>` (per-AF cost)

    Values are pulled from `isis_config`; blank/None values are
    skipped (FRR default remains in effect). The `circuit_type`
    argument stays optional because FF10 (MED) is out of the HIGH
    slice — kept as a parameter for the follow-up.
    """
    lines: List[str] = []
    _hi = str(isis_config.get("hello_interval") or "").strip()
    _hm = str(isis_config.get("hello_multiplier") or "").strip()
    _mt = str(isis_config.get("metric") or "").strip()
    if _hi:
        lines.append(f" isis hello-interval {_hi}")
    if _hm:
        lines.append(f" isis hello-multiplier {_hm}")
    if _mt:
        lines.append(f" isis metric {_mt}")
    if circuit_type:
        lines.append(f" isis circuit-type {circuit_type}")
    return lines


try:
    import docker.errors
except ImportError:
    # docker package not available
    docker = None

logger = logging.getLogger(__name__)

_NEIGHBOR_LINES = tuple((re.compile(pattern), keys) for pattern, keys in (
    (r"Interface: (\S+), Level: (\d+), State: ([^,]+)", ("interface", "level", "state")),
    (r"Adjacency flaps: .*, Last: (\S+) ago", ("uptime",)),
    (r"Circuit type: ([^,]+), Speaks: (.+)", ("circuit_type", "speaks")),
    (r"SNPA: ([^,]+)", ("snpa",)),
    (r"LAN Priority: (\d+)", ("priority",)),
))
_NEIGHBOR_ADDRESSES = {"Area Address(es):": "net", "IPv4 Address(es):": "ipv4_address",
                       "IPv6 Address(es):": "ipv6_link_local",
                       "Global IPv6 Address(es):": "ipv6_global"}


def _neighbors_in_text(text: str) -> List[Dict[str, Any]]:
    """All neighbors, from "show isis neighbor detail". Its JSON has only one of
    each interface: FRR writes them over each other, also those of two levels.
    A neighbor that has the same state on both levels is one neighbor here."""
    found: List[Dict[str, Any]] = []
    area = below = ""
    for line in text.splitlines():
        said = line.strip()
        if line.startswith("Area "):
            area = said[5:].rstrip(":")
        elif not said:
            below = ""
        elif re.match(r" \S", line):
            found.append({"state": "Down", "type": "ISIS", "interface": "", "area": area,
                          "level": "", "net": "", "system_id": said, "priority": "64",
                          "uptime": "", "circuit_type": "", "speaks": "", "snpa": "",
                          "ipv4_address": "", "ipv6_link_local": "", "ipv6_global": ""})
        elif not found:
            continue
        elif said in _NEIGHBOR_ADDRESSES:
            below = _NEIGHBOR_ADDRESSES[said]
        elif said.endswith(":"):
            below = ""
        elif below and line.startswith("      "):
            found[-1][below] = found[-1][below] or said
        else:
            for pattern, keys in _NEIGHBOR_LINES:
                match = pattern.match(said)
                if match:
                    found[-1].update(zip(keys, match.groups()))
    neighbors: Dict[Any, Dict[str, Any]] = {}
    for one in found:
        one["state"] = "Up" if one["state"].strip() == "Up" else "Down"
        one["level"] = _level_name(one["level"])
        key = one["area"], one["system_id"], one["interface"], one["state"]
        if key in neighbors and neighbors[key]["level"] != one["level"]:
            neighbors[key]["level"] = "Level-1-2"
        else:
            neighbors[key] = one
    return list(neighbors.values())


def _level_name(number: Any) -> str:
    """FRR counts Level 1 as 1 and Level 2 as 2, so 3 is both of them, which a
    neighbor on a point-to-point link has. It was shown as "Level-3"."""
    return "Level-1-2" if str(number) == "3" else f"Level-{number or 2}"


# v0.5.432: a neighbor FRR 8.5 keeps on a point-to-point link although it is
# down and says nothing; it takes no other one there.
_STUCK_NEIGHBOR = re.compile(r"Interface: (\S+), Level: \S+, State: Down\s+Expiring")


def reopen_isis_link(container: Any, device_id: str, interface: str) -> None:
    """Take a point-to-point link down and up in isisd, so that it drops its
    neighbor. Not when IS-IS has left the interface meanwhile."""
    from utils.frr_docker import _exec_run_with_timeout
    with _isis_device_lock(device_id):
        config = _exec_run_with_timeout(container, "vtysh -c 'show running-config'", timeout_sec=5)
        text = config.output.decode(errors="replace") if config is not None and config.exit_code == 0 else ""
        block = re.search(rf"^interface {re.escape(interface)}(?: vrf \S+)?\n(.*?)^exit", text, re.M | re.S)
        if not block or " isis network point-to-point" not in block.group(1):
            return
        _exec_run_with_timeout(container, [
            "vtysh", "-c", "configure terminal", "-c", f"interface {interface}",
            "-c", "no isis network point-to-point", "-c", "isis network point-to-point"], timeout_sec=10)


def get_isis_status(device_id: str, device_name: str, container_id: str) -> Dict[str, Any]:
    """
    Get ISIS status from FRR container.
    
    Args:
        device_id: Device identifier
        device_name: Device name
        container_id: Docker container ID
        
    Returns:
        Dictionary containing ISIS status information
    """
    try:
        import subprocess

        # Scope ISIS show commands to the device's VRF so we read
        # state from the right isisd instance. Same rationale as the
        # BGP/OSPF status-query fixes — without the `vrf <name>`
        # qualifier the queries hit the default-VRF instance which
        # has no IS-IS configured in our per-device-VRF model.
        _scope = _isis_vrf_suffix(device_id).strip()  # "vrf <name>" or ""
        _scope_suffix = f" {_scope}" if _scope else ""

        # v0.5.362 (audit isis-shell-true-interpolation, A7): switch
        # from `shell=True` with an interpolated `container_id` /
        # `_scope_suffix` to argv-list form. `container_id` is
        # currently always a UUID and `_scope_suffix` comes from a
        # derived VRF name, but nothing in this file enforces that
        # — a future refactor that passes user-provided text through
        # would open a shell-injection path. Argv form eliminates
        # that class of bug entirely.
        _scope_argv = (f" {_scope}" if _scope else "")
        neighbor_cmd = [
            "docker", "exec", container_id, "vtysh",
            "-c", f"sh isis{_scope_argv} nei det json",
            "-c", f"sh isis{_scope_argv} nei det",
        ]
        neighbor_result = subprocess.run(
            neighbor_cmd, shell=False, capture_output=True, text=True, timeout=10,
        )

        summary_cmd = [
            "docker", "exec", container_id, "vtysh",
            "-c", f"sh isis{_scope_argv} summary json",
        ]
        summary_result = subprocess.run(
            summary_cmd, shell=False, capture_output=True, text=True, timeout=10,
        )
        
        isis_status = {
            "isis_running": False,
            "isis_established": False,
            "isis_state": "Down",
            "neighbors": [],
            "areas": [],
            "system_id": "",
            "net": "",
            "uptime": None
        }
        
        # Parse ISIS summary
        if summary_result.returncode == 0 and summary_result.stdout.strip():
            try:
                summary_data = json.loads(summary_result.stdout.strip())
                
                # Only mark ISIS as running if there's actual ISIS configuration
                # Empty dict {} means ISIS is not configured
                if summary_data and isinstance(summary_data, dict) and len(summary_data) > 0:
                    # Extract basic ISIS information
                    isis_status["system_id"] = summary_data.get("system-id", "")
                    isis_status["uptime"] = summary_data.get("up-time", "")
                    
                    # Check if ISIS is actually configured (has system-id or areas)
                    if isis_status["system_id"] or summary_data.get("areas"):
                        isis_status["isis_running"] = True
                        isis_status["isis_state"] = "Running"
                
                # Extract areas information
                areas = summary_data.get("areas", [])
                for area in areas:
                    area_info = {
                        "area": area.get("area", ""),
                        "net": area.get("net", ""),
                        "levels": area.get("levels", [])
                    }
                    isis_status["areas"].append(area_info)
                    
                    # Set ISIS net from first area
                    if not isis_status["net"]:
                        isis_status["net"] = area_info["net"]
                
            except json.JSONDecodeError as e:
                logger.warning(f"[ISIS] Failed to parse ISIS summary JSON: {e}")
        
        # Parse ISIS neighbors
        if neighbor_result.returncode == 0 and neighbor_result.stdout.strip():
            try:
                answer = neighbor_result.stdout.strip()
                neighbor_data, end = json.JSONDecoder().raw_decode(answer)
                isis_status["neighbors"] = _neighbors_in_text(answer[end:])
                isis_status["stuck_on"] = _STUCK_NEIGHBOR.findall(answer[end:])

                # The text has all of them.
                areas = [] if isis_status["neighbors"] else neighbor_data.get("areas", [])
                for area in areas:
                    circuits = area.get("circuits", [])
                    for circuit in circuits:
                        interface_info = circuit.get("interface", {})
                        adj_info = circuit.get("adj", "")

                        # v0.5.264 (audit ISIS-F7): the circuit's
                        # `interface.state` is the LINK admin state
                        # (Up on any admin-up L2 iface, no matter
                        # whether an ISIS adjacency actually formed).
                        # An admin-up interface with no adjacency
                        # heard-from produces a `state: "Up"` here.
                        # Determine per-adjacency Up-ness by
                        # checking the adjacency's own state
                        # (isisd's JSON exposes it under
                        # `adjacencies[].state` on newer FRR; when
                        # missing, fall back to the presence of a
                        # non-empty system_id — an isolated circuit
                        # has adj == "").
                        _adj_list = circuit.get("adjacencies") or []
                        _adj_state = None
                        if _adj_list and isinstance(_adj_list, list):
                            first = _adj_list[0] or {}
                            _adj_state = str(first.get("state") or "").strip()
                        # Explicit Up flags: FRR variants use "Up",
                        # "Init", "Down", "Failed". Treat only "Up"
                        # as established. When _adj_state is None
                        # (older isisd JSON), fall back to system_id
                        # non-empty AS a weak signal — but ONLY
                        # combined with iface state Up.
                        _iface_state_up = str(interface_info.get("state") or "").strip() == "Up"
                        if _adj_state:
                            _neigh_up = _adj_state == "Up"
                        else:
                            _neigh_up = _iface_state_up and bool(adj_info)

                        neighbor_info = {
                            "state": "Up" if _neigh_up else "Down",
                            "type": "ISIS",
                            "interface": interface_info.get("name", ""),
                            "area": area.get("area", ""),
                            "level": _level_name(circuit.get("level")),
                            "net": interface_info.get("area-address", {}).get("isonet", ""),
                            "system_id": adj_info,
                            "priority": "64",  # Default priority
                            "uptime": interface_info.get("last-ago", ""),
                            "circuit_type": interface_info.get("circuit-type", ""),
                            "speaks": interface_info.get("speaks", ""),
                            "snpa": interface_info.get("snpa", ""),
                            "ipv4_address": interface_info.get("ipv4-address", {}).get("ipv4", ""),
                            "ipv6_link_local": interface_info.get("ipv6-link-local", {}).get("ipv6", ""),
                            "ipv6_global": interface_info.get("ipv6-global", {}).get("ipv6", "")
                        }

                        isis_status["neighbors"].append(neighbor_info)

                # v0.5.264 (audit ISIS-F7): only mark Established
                # when at least one adjacency is actually Up. Pre-fix
                # ANY listed circuit (even admin-up-with-no-peer)
                # flipped isis_established → True, turning the UI
                # chip green on isolated interfaces.
                _any_up = any(n.get("state") == "Up" for n in isis_status["neighbors"])
                if _any_up:
                    isis_status["isis_established"] = True
                    isis_status["isis_state"] = "Established"
                else:
                    isis_status["isis_state"] = "Running"
                    
            except json.JSONDecodeError as e:
                logger.warning(f"[ISIS] Failed to parse ISIS neighbor JSON: {e}")
        
        # If no neighbors but ISIS is running, set state to Running
        if isis_status["isis_running"] and not isis_status["neighbors"]:
            isis_status["isis_state"] = "Running"
        
        logger.info(f"[ISIS] Status for {device_name}: {isis_status['isis_state']}, {len(isis_status['neighbors'])} neighbors")
        return isis_status
        
    except subprocess.TimeoutExpired:
        logger.error(f"[ISIS] Timeout getting ISIS status for {device_name}")
        return {
            "isis_running": False,
            "isis_established": False,
            "isis_state": "Timeout",
            "neighbors": [],
            "areas": [],
            "system_id": "",
            "net": "",
            "uptime": None
        }
    except Exception as e:
        logger.error(f"[ISIS] Error getting ISIS status for {device_name}: {e}")
        return {
            "isis_running": False,
            "isis_established": False,
            "isis_state": "Error",
            "neighbors": [],
            "areas": [],
            "system_id": "",
            "net": "",
            "uptime": None
        }

# v0.5.428: was "show isis", which FRR rejects as incomplete: a running
# isisd never counted as ready, and every configure waited in vain.
_ISISD_PROBE = "vtysh -c 'show isis summary'"


def wait_for_isisd(device_id: str, device_name: str = None, attempts: int = 10) -> None:
    """v0.5.428: wait until isisd answers, for about ``attempts`` seconds.

    start-frr.sh starts isisd last, some 10 s after the container. Device
    Start waits 5 s and configure 4 s more, so IS-IS alone on a stopped
    device was never restored. Not inside configure: it holds the lock,
    and a Stop or Delete would wait as well. Reports nothing; configure
    does."""
    import time
    from utils.frr_docker import FRRDockerManager, _exec_run_with_timeout
    try:
        frr_manager = FRRDockerManager()
        container = frr_manager.client.containers.get(frr_manager._get_container_name(device_id, device_name))
        for _ in range(attempts):
            result = _exec_run_with_timeout(container, _ISISD_PROBE, timeout_sec=3)
            if result is None or result.exit_code == 0:
                return
            time.sleep(1)
    except Exception as e:
        logger.debug(f"[ISIS] Could not wait for isisd of {device_name} ({device_id}): {e}")


def configure_isis_neighbor(device_id: str, isis_config: Dict[str, Any], device_name: str = None, ipv4: str = None, ipv6: str = None, removals: int = None, request: int = None, restore: bool = False) -> bool:
    """Configure ISIS for a device in FRR container.

    v0.5.417 (audit stream-FF8): public wrapper acquires the per-
    device lock, then dispatches to `_configure_isis_neighbor_locked`.

    v0.5.428: ``removals`` is isis_removal_count() from before
    ``isis_config`` was read. IS-IS deleted since then: nothing is
    configured or saved, and that is no failure. The same when a later
    request than ``request`` (isis_request_number()) got through.
    ``restore``: isis_config is the row's, not one the request brought.
    """
    with isis_unless_removed(device_id, removals) as wanted:
        _note_isis_error("")
        if not wanted:
            logger.info(f"[ISIS CONFIGURE] Skipping {device_name} ({device_id}): IS-IS was deleted meanwhile")
            return True
        if isis_request_outdated(device_id, request, "restore" if restore else "config"):
            logger.info(f"[ISIS CONFIGURE] Skipping {device_name} ({device_id}): a later request changed IS-IS meanwhile")
            return True
        ok = _configure_isis_neighbor_locked(
            device_id, isis_config, device_name=device_name, ipv4=ipv4, ipv6=ipv6,
        )
        return ok if restore else _isis_request_done(device_id, ok, request, "config")


def _configure_isis_neighbor_locked(device_id: str, isis_config: Dict[str, Any], device_name: str = None, ipv4: str = None, ipv6: str = None) -> bool:
    """Locked body of configure_isis_neighbor. Never call directly —
    always go through `configure_isis_neighbor` so the per-device
    lock is held for the duration of the vtysh session."""
    try:
        from utils.frr_docker import FRRDockerManager

        logging.info(f"[ISIS CONFIGURE] Configuring ISIS for device {device_name} ({device_id})")

        # v0.5.417 (audit stream-FF5 + FF9): validate NET at the top
        # so we bail before touching the container if the operator
        # never configured one (or gave us garbage).
        # v0.5.428: pass system_id so a short area is composed into a
        # full NET instead of being rejected ("NET too short").
        try:
            area_id_validated = _resolve_isis_net(
                isis_config.get("area_id"), device_id=device_id,
                system_id=isis_config.get("system_id"),
            )
        except IsisNetError as _net_exc:
            logging.error(f"[ISIS CONFIGURE] {_net_exc}")
            _note_isis_error(_net_exc)
            return False

        # v0.5.417 (audit stream-FF2): probe VRF early so a
        # misconfigured device can't push router-level config into
        # the default VRF.
        try:
            _vrf_suffix = _isis_vrf_suffix(device_id)
        except IsisVrfProbeError as _vrf_exc:
            logging.error(f"[ISIS CONFIGURE] {_vrf_exc}")
            _note_isis_error(_vrf_exc)
            return False
        
        frr_manager = FRRDockerManager()
        container_name = frr_manager._get_container_name(device_id, device_name)
        logger.info(f"[ISIS CONFIGURE] Using container {container_name} for device {device_name} ({device_id})")
        container = frr_manager.client.containers.get(container_name)
        _stop_isis_in_former_container(frr_manager, device_id, device_name)
        _note_isis_error("")
        
        # Wait for container to be ready and daemons to start
        # Optimized to match BGP performance: fewer retries, faster timeout
        # v0.5.362 (audit isis-configure-blocks-flask-20s, A3): pre-fix
        # max_retries=10 × retry_delay=2s = 20s of sync `time.sleep`
        # inside a Flask HTTP worker. UI spinner appeared frozen; a
        # concurrent Apply on a second device queued 20s behind. Cap
        # total wait at ~5s (retries × delay + exec_run timeouts)
        # which is enough headroom for the common "container just
        # started" case; slower startups will fail the check and log
        # "not ready … proceeding anyway", same recovery as before.
        import time
        max_retries = 5
        retry_delay = 1
        
        def exec_run_with_timeout(cmd, timeout_sec=3):
            """Execute container.exec_run with a timeout using threading.
            Reduced timeout from 5s to 3s for faster checks (matching BGP speed)."""
            result = [None]
            exception = [None]
            
            def run_exec():
                try:
                    result[0] = container.exec_run(cmd)
                except Exception as e:
                    exception[0] = e
            
            exec_thread = threading.Thread(target=run_exec, daemon=True)
            exec_thread.start()
            exec_thread.join(timeout=timeout_sec)
            
            if exec_thread.is_alive():
                # Thread is still running - timeout occurred
                logger.warning(f"[ISIS CONFIGURE] exec_run timeout after {timeout_sec}s - command may not have completed")
                return None
            elif exception[0]:
                raise exception[0]
            else:
                return result[0]
        
        isisd_ready = False
        for attempt in range(max_retries):
            try:
                # Check if isisd is ready by running an ISIS-specific command (like BGP does)
                # This ensures isisd is actually ready to accept configuration commands
                check_result = exec_run_with_timeout(_ISISD_PROBE, timeout_sec=3)
                check_output = check_result.output.decode('utf-8') if isinstance(check_result.output, bytes) else str(check_result.output) if check_result else ""
                output_lower = check_output.lower() if check_output else ""

                if check_result and check_result.exit_code == 0 and "isisd is not running" not in output_lower:
                    isisd_ready = True
                    logger.info(f"[ISIS CONFIGURE] Container and FRR daemons ready for {device_name} (attempt {attempt + 1})")
                    break
                else:
                    # ISIS daemon not ready yet or timeout
                    logger.debug(f"[ISIS CONFIGURE] ISIS daemon not ready yet (attempt {attempt + 1}/{max_retries}) - output: {check_output.strip() if check_output else 'No output'}")
            except Exception as e:
                # Container exec failed
                logger.debug(f"[ISIS CONFIGURE] Container exec failed (attempt {attempt + 1}/{max_retries}): {e}")
            
            if attempt < max_retries - 1:
                time.sleep(retry_delay)
            else:
                if not isisd_ready:
                    logger.warning(f"[ISIS CONFIGURE] ISIS daemon not ready after {max_retries} attempts for {device_name}, proceeding anyway (may fail)")
        
        # Extract ISIS configuration (handle None values - use default if None)
        # v0.5.417 (audit stream-FF5): NEVER fall back to the shared
        # hardcoded default `49.0001.0000.0000.0001.00`. The NET has
        # already been validated at the top of this function and
        # `area_id_validated` is guaranteed to be a well-formed NET.
        area_id = area_id_validated
        # v0.5.428: the stored System ID is the one embedded in the NET
        # FRR actually runs. Pre-fix it was the raw `system_id` field
        # (or a shared "0000.0000.0001" default), which never reached
        # FRR and could disagree with `net`.
        system_id = system_id_from_net(area_id) or isis_config.get("system_id") or ""
        level = isis_config.get("level") or "Level-2"
        hello_interval = isis_config.get("hello_interval") or "10"
        hello_multiplier = isis_config.get("hello_multiplier") or "3"
        metric = isis_config.get("metric") or "10"
        
        # Convert level to FRR format
        level_map = {
            "Level-1": "level-1-only",
            "Level-2": "level-2-only", 
            "Level-1-2": "level-1-2"
        }
        frr_level = level_map.get(level, "level-2-only")
        
        # Get device data to determine interface and address families
        from utils.device_database import DeviceDatabase
        device_db = DeviceDatabase()
        device_data = device_db.get_device(device_id) if device_id else None
        
        # v0.5.428: same rule as start and stop. Pre-fix the configured
        # name was used as sent; the client's Add IS-IS sends "vlan0"
        # for an untagged device, so IS-IS ran on an interface that
        # does not exist and the adjacency never came up.
        interface = resolve_isis_interface(isis_config, device_data, use_stored=False)
        if not interface:
            logging.error(
                f"[ISIS CONFIGURE] No usable interface for device {device_name} "
                f"({device_id}): isis_config has {isis_config.get('interface')!r}"
            )
            _note_isis_error("no usable interface configured")
            return False
        
        # The actual config values used (with defaults applied), not the original input
        saved_isis_config = {
            'interface': interface,
            'area_id': area_id,
            'system_id': system_id,
            'level': level,
            'hello_interval': hello_interval,
            'hello_multiplier': hello_multiplier,
            'metric': metric,
            **{k: isis_config[k] for k in ("ipv4_enabled", "ipv6_enabled", "network_type") if k in isis_config},
        }
        # The client takes the row's config over, so a list that is
        # missing here would be missing in its next Apply.
        _with_pools = with_attached_route_pools(device_db, device_id, isis_config)
        if "route_pools" in _with_pools:
            saved_isis_config['route_pools'] = _with_pools["route_pools"]
        
        # Determine address families based on configured IPs (from the
        # database if not provided) and the config's per-family flags
        enable_ipv4, enable_ipv6 = isis_families(isis_config, device_data, ipv4, ipv6)
        if not (enable_ipv4 or enable_ipv6) and _isis_families_off(isis_config, device_data):
            _stop_isis_without_family(device_id, device_name, isis_config, device_data)
            if device_data:
                device_db.update_device(device_id, {'isis_config': saved_isis_config})
            return False
        
        # Build ISIS configuration commands (configure router first, then interfaces)
        # Note: Global router-id is configured in frr_docker.py when container is created
        # Note: Interface IP addresses (IPv4/IPv6) are configured via frr.conf.template
        # when the container is created, not via vtysh commands here
        logging.info(f"[ISIS CONFIGURE] About to build ISIS commands - enable_ipv4={enable_ipv4}, enable_ipv6={enable_ipv6}, area_id={area_id}, interface={interface}, frr_level={frr_level}")

        # v0.5.428: REPLACE the running NET, don't add next to it.
        # Pre-fix only `net <new>` was sent: FRR rejected a NET with a
        # different System ID ("System ID must not change when defining
        # additional area addresses" -> configure False -> HTTP 500,
        # old NET kept) and silently added a second area address for
        # an area-only change. That made a System ID / NET edit on a
        # running device (the way to fix colliding default NETs) a
        # no-op. Read the NETs FRR has for this instance; if the
        # running config can't be read, fall back to the NET this
        # device was last configured with (DB `isis_net`).
        _running_nets = None
        try:
            _rc = exec_run_with_timeout("vtysh -c 'show running-config'", timeout_sec=5)
            if _rc is not None and _rc.exit_code == 0:
                _running_nets = _isis_running_nets(
                    _rc.output, f"router isis CORE{_vrf_suffix}",
                )
        except Exception as _rc_exc:
            logging.warning(f"[ISIS CONFIGURE] Could not read running config for stale NETs: {_rc_exc}")
        if _running_nets is None:
            _prev_net = device_data.get("isis_net") if isinstance(device_data, dict) else None
            _running_nets = [_prev_net] if _prev_net else []
        _stale_net_lines = _isis_stale_net_lines(_running_nets, area_id)
        if _stale_net_lines:
            logging.info(f"[ISIS CONFIGURE] Replacing NET(s) for {device_name}: {_stale_net_lines} -> net {area_id}")

        vtysh_commands = [
            "configure terminal",
            # Configure router-level ISIS first. The optional ` vrf <name>`
            # suffix scopes this isisd instance to the device's Linux
            # VRF so multi-device-on-same-NIC deployments don't share
            # an IS-IS RIB. The suffix was probed at the top of this
            # function via `_vrf_suffix` (FF2 fail-closed).
            f"router isis CORE{_vrf_suffix}",
            f"is-type {frr_level}",
            LSP_AT_ONCE,
            *_stale_net_lines,
            f"net {area_id}",
            *_isis_no_redistribute_lines(isis_config, device_data),
            "exit",
            # Configure interface ISIS
            f"interface {interface}",
        ]

        # Add IPv4 or IPv6 ISIS routing based on configured addresses
        vtysh_commands.extend(isis_family_lines(isis_config, device_data, enable_ipv4, enable_ipv6))

        vtysh_commands.append(isis_network_line(isis_config))
        # v0.5.417 (audit stream-FF1): emit the per-interface timer
        # and metric lines the operator picked in the UI. Pre-fix
        # `hello_interval` / `hello_multiplier` / `metric` were saved
        # to the DB and shown back in the UI but never touched vtysh.
        vtysh_commands.extend(_isis_interface_timer_lines(isis_config))
        vtysh_commands.append("exit")
        
        # Add the loopback to ISIS if the device has loopback IPs (by
        # its loopback IPs, not the main interface's)
        _loopback_lines = _isis_loopback_lines(isis_config, device_data)
        logging.info(f"[ISIS CONFIGURE] Loopback lines for {device_name}: {_loopback_lines or 'none (no loopback IP)'}")
        vtysh_commands.extend(_loopback_lines)
        
        vtysh_commands.extend([
            "end",
            "write"
        ])
        
        # Filter out Nones from optional lines
        vtysh_commands = [c for c in vtysh_commands if c]
        
        # Execute commands using here document
        logging.info(f"[ISIS CONFIGURE] About to execute commands - vtysh_commands length: {len(vtysh_commands)}")
        config_commands = "\n".join(vtysh_commands)
        exec_cmd = f"vtysh << 'EOF'\n{config_commands}\nEOF"
        logging.info(f"[ISIS CONFIGURE] Executing ISIS configuration commands")
        logging.info(f"[ISIS CONFIGURE] Commands list: {vtysh_commands}")
        logging.info(f"[ISIS CONFIGURE] Full here-doc command:\n{exec_cmd}")
        
        # Use timeout wrapper to prevent hanging if container is not ready
        # Use longer timeout (30s) for full configuration execution (ISIS config can take time)
        with own_frames_only(container, interface):
            result = exec_run_with_timeout(["bash", "-c", exec_cmd], timeout_sec=30)
        if not result:
            logging.error(f"[ISIS CONFIGURE] Command timed out or failed (no result) - container may not be ready or command took too long")
            _note_isis_error("vtysh timed out")
            return False
        
        logging.info(f"[ISIS CONFIGURE] Command exit code: {result.exit_code}")
        try:
            _out = result.output.decode()
        except Exception:
            _out = str(result.output)
        if _out:
            logging.debug(f"[ISIS CONFIGURE] vtysh output:\n{_out}")
            if "isisd is not running" in _out.lower():
                logging.error(f"[ISIS CONFIGURE] Unable to configure ISIS because isisd daemon is not running")
                _note_isis_error("isisd is not running")
                return False
        
        if result.exit_code != 0:
            logging.error(f"[ISIS CONFIGURE] Command failed: {_out}")
            _note_isis_error(_vtysh_first_error(_out) or f"vtysh exit code {result.exit_code}")
            return False
        # v0.5.417 (audit stream-FF3): vtysh returns rc=0 even when
        # commands are rejected — scan output for `%` markers.
        if _vtysh_output_has_error(_out):
            logging.error(
                f"[ISIS CONFIGURE] vtysh output contained error markers "
                f"despite rc=0; refusing to report success. Output:\n{_out}"
            )
            _note_isis_error(_vtysh_first_error(_out))
            return False
        logging.info(f"[ISIS CONFIGURE] ✅ ISIS configuration successful")
        
        # Update database with ISIS config and status
        try:
            from utils.device_database import DeviceDatabase
            from datetime import datetime, timezone
            device_db = DeviceDatabase()
            update_data = {
                'isis_config': saved_isis_config,  # Save actual ISIS configuration values used
                'isis_running': True,
                'isis_established': False,  # Set to False initially - monitor will update when actually established
                'isis_state': 'Starting',
                'isis_system_id': system_id,
                'isis_net': area_id,
                'last_isis_check': datetime.now(timezone.utc).isoformat(),
                'isis_manual_override': False,
                'isis_manual_override_time': None
            }
            device_db.update_device(device_id, update_data)
            logging.info(f"[ISIS CONFIGURE] Updated ISIS config and status in database for device {device_name}")
        except Exception as e:
            logging.warning(f"[ISIS CONFIGURE] Failed to update ISIS config and status in database: {e}")
        
        logging.info(f"[ISIS CONFIGURE] ✅ Successfully configured ISIS for {device_name}")
        return True
        
    except Exception as e:
        logging.error(f"[ISIS CONFIGURE] Error configuring ISIS: {e}")
        _note_isis_error(e)
        return False

def start_isis_neighbor(device_id: str, device_name: str, container_id: str, isis_config: Dict[str, Any], removals: int = None, request: int = None, restore: bool = False) -> bool:
    """
    Start ISIS on a device.

    v0.5.417 (audit stream-FF8): public wrapper acquires the per-
    device lock, then dispatches to `_start_isis_neighbor_locked`.

    Args:
        device_id: Device identifier
        device_name: Device name
        container_id: Docker container ID
        isis_config: ISIS configuration
        removals, request, restore: as in configure_isis_neighbor

    Returns:
        True if successful, False otherwise
    """
    with isis_unless_removed(device_id, removals) as wanted:
        _note_isis_error("")
        if not wanted:
            logger.info(f"[ISIS START] Skipping {device_name} ({device_id}): IS-IS was deleted meanwhile")
            return True
        if isis_request_outdated(device_id, request, "restore" if restore else "start"):
            logger.info(f"[ISIS START] Skipping {device_name} ({device_id}): a later request changed IS-IS meanwhile")
            return True
        return _isis_request_done(device_id, _start_isis_neighbor_locked(
            device_id, device_name, container_id, isis_config), request, "start")


def _start_isis_neighbor_locked(device_id: str, device_name: str, container_id: str, isis_config: Dict[str, Any]) -> bool:
    """Locked body of start_isis_neighbor. Never call directly — go
    through `start_isis_neighbor` so the per-device lock is held for
    the whole vtysh session."""
    try:
        # Normalize isis_config if passed as JSON string
        if isinstance(isis_config, str):
            try:
                parsed = json.loads(isis_config)
                if isinstance(parsed, str):
                    parsed = json.loads(parsed)
                isis_config = parsed if isinstance(parsed, dict) else {}
            except Exception:
                isis_config = {}

        # Resolve container (always use Docker SDK exec for reliability)
        from utils.frr_docker import FRRDockerManager
        frr_manager = FRRDockerManager()
        container_name = frr_manager._get_container_name(device_id, device_name)
        container = frr_manager.client.containers.get(container_name)
        _stop_isis_in_former_container(frr_manager, device_id, device_name)
        _note_isis_error("")

        # Determine the interface to bring up ISIS on.
        # v0.5.428: normalised (the client sends its UI label, e.g.
        # "TG 0 - ngt0") and picked by configure's rule. Pre-fix a
        # tagged device got the configured interface AND vlan<N>; with
        # the label resolved, that would enable IS-IS on the shared
        # parent port as well.
        device_data = None
        try:
            from utils.device_database import DeviceDatabase
            device_db = DeviceDatabase()
            device_data = device_db.get_device(device_id)
        except Exception as _db_exc:
            logger.warning(f"[ISIS START] device lookup for the interface failed: {_db_exc}")
        _start_iface = resolve_isis_interface(isis_config, device_data)
        interfaces_to_enable = [_start_iface] if _start_iface else []
        # v0.5.417 (audit stream-FF7): NEVER fall back to hardcoded
        # `vlan20`. Pre-fix this was the sole "start something" path
        # when the device had no configured interface and no VLAN
        # column, meaning device D's Start could reach across the
        # host and bring up device E's shared `vlan20`. Fail-loud
        # instead — the operator must configure an interface.
        if not interfaces_to_enable:
            logger.error(
                f"[ISIS START] No interface configured for device {device_name} "
                f"({device_id}) and no VLAN column in the DB. Refusing to fall "
                f"back to hardcoded `vlan20` (v0.5.417 FF7)."
            )
            _note_isis_error("no usable interface configured")
            return False

        # Also ensure router-level config is present to match what stop removes
        # Compute router-level parameters
        # v0.5.417 (audit stream-FF5 + FF9): validate the operator-
        # supplied NET; no hardcoded fallback.
        try:
            area_id = _resolve_isis_net(
                isis_config.get("area_id"), device_id=device_id,
                system_id=isis_config.get("system_id"),  # v0.5.428
            )
        except IsisNetError as _net_exc:
            logger.error(f"[ISIS START] {_net_exc}")
            _note_isis_error(_net_exc)
            return False
        level = isis_config.get("level", "Level-2")
        level_map = {"Level-1": "level-1-only", "Level-2": "level-2-only", "Level-1-2": "level-1-2"}
        frr_level = level_map.get(level, "level-2-only")

        # v0.5.417 (audit stream-FF2): VRF probe fail-closed so a
        # missing / mis-registered VRF can't route config into the
        # default routing instance.
        try:
            _vrf_suffix = _isis_vrf_suffix(device_id)
        except IsisVrfProbeError as _vrf_exc:
            logger.error(f"[ISIS START] {_vrf_exc}")
            _note_isis_error(_vrf_exc)
            return False

        # Determine address families based on device IP configuration.
        # v0.5.362 (audit isis-db-fallback-double-af, A2): pre-fix, on
        # ANY exception the fallback set both `enable_ipv4=True` and
        # `enable_ipv6=True` — so a transient sqlite lock during
        # Start ISIS on a v4-only device pushed `ipv6 router isis
        # CORE` onto an interface that had no v6 address, adjacency
        # never came up over v6, and `isis_state` stuck at Starting.
        # Now: prefer isis_config's `ipv4_enabled` / `ipv6_enabled`
        # flags (v0.5.205 populates these from the operator's per-AF
        # checkboxes) — that's the operator's stated intent, safe to
        # trust even when the DB read fails. Fall back to v4-only if
        # even the config lacks the flags, matching the historical
        # v4-default and avoiding false-v6 adjacency attempts.
        try:
            from utils.device_database import DeviceDatabase
            device_db = DeviceDatabase()
            device_data = device_db.get_device(device_id)
            enable_ipv4, enable_ipv6 = isis_families(isis_config, device_data)
        except Exception as _db_exc:
            logger.warning(
                "[ISIS START] v0.5.362 device_db read failed for %s: %s "
                "— falling back to isis_config's per-AF flags "
                "(operator intent) instead of enabling both", device_id, _db_exc,
            )
            # v0.5.205 stores ipv4_enabled / ipv6_enabled in the
            # per-protocol config dict. Trust that when the DB is
            # unavailable. Final fallback is v4-only, NOT both.
            _cfg_v4 = isis_config.get("ipv4_enabled")
            _cfg_v6 = isis_config.get("ipv6_enabled")
            if _cfg_v4 is not None or _cfg_v6 is not None:
                enable_ipv4 = bool(_cfg_v4) if _cfg_v4 is not None else False
                enable_ipv6 = bool(_cfg_v6) if _cfg_v6 is not None else False
            else:
                enable_ipv4 = True
                enable_ipv6 = False

        if not (enable_ipv4 or enable_ipv6) and _isis_families_off(isis_config, device_data):
            _stop_isis_without_family(device_id, device_name, isis_config, device_data)
            return False

        # Ensure router process first, then enable interface (some FRR builds require router before interface attach)
        # Note: Global router-id is configured in frr_docker.py when container is created
        # VRF suffix scopes the IS-IS instance to the device's Linux
        # VRF when multi-device-on-same-iface is in use.
        # v0.5.417 (audit stream-FF6): the pre-fix builder unconditionally
        # issued `no net 49.0001.0000.0000.0001.00` — meaning any device
        # whose NET the operator had explicitly set to that value would
        # get it stripped every Start, and any two devices in the same
        # lab that ever fell back to that same hardcoded NET landed
        # with duplicate system-IDs in the same area (LSDB corruption).
        # The new NET is set unconditionally from the validated operator
        # input, and no hardcoded default is touched.
        vtysh_commands = [
            "configure terminal",
            f"router isis CORE{_vrf_suffix}",
            f"is-type {frr_level}",
            LSP_AT_ONCE,
            f"net {area_id}",
            *_isis_no_redistribute_lines(isis_config, device_data),
            "exit",
        ]
        for iface in interfaces_to_enable:
            vtysh_commands.append(f"interface {iface}")
            # Add IPv4 or IPv6 based on configured addresses
            vtysh_commands.extend(isis_family_lines(isis_config, device_data, enable_ipv4, enable_ipv6))
            vtysh_commands.append(isis_network_line(isis_config))
            # v0.5.417 (audit stream-FF1): per-interface timer +
            # metric lines that used to be silently dropped.
            vtysh_commands.extend(_isis_interface_timer_lines(isis_config))
            vtysh_commands.append("exit")
        # v0.5.428: stop takes IS-IS off lo; keep advertising it.
        vtysh_commands.extend(_isis_loopback_lines(isis_config, device_data))
        # Remove None entries from optional lines
        vtysh_commands = [c for c in vtysh_commands if c]
        vtysh_commands.extend(["end", "write"])

        cmd_input = "\n".join(vtysh_commands)

        # Use Docker SDK exec with here-doc
        logger.info(f"[ISIS START] Using container SDK for {device_name} (container {container_name})")
        untagged = next((i for i in interfaces_to_enable if not is_vlan_interface(i)), "")
        with own_frames_only(container, untagged):
            result = container.exec_run(["bash", "-c", f"vtysh << 'EOF'\n{cmd_input}\nEOF" ])
        exit_code = result.exit_code
        stdout = result.output.decode() if isinstance(result.output, (bytes, bytearray)) else str(result.output)
        logger.info(f"[ISIS START] exit_code={exit_code}")
        if stdout:
            logger.debug(f"[ISIS START] vtysh output:\n{stdout}")

        # v0.5.428: as in configure; vtysh exits 0 here as well
        if "isisd is not running" in stdout.lower():
            logger.error(f"[ISIS START] Unable to start ISIS for {device_name}: isisd is not running")
            _note_isis_error("isisd is not running")
            return False

        # v0.5.417 (audit stream-FF3): vtysh returns rc=0 even when
        # it rejects individual lines; scan output for `%` markers.
        if exit_code == 0 and _vtysh_output_has_error(stdout):
            logger.error(
                f"[ISIS START] vtysh output for {device_name} contained "
                f"error markers despite rc=0; refusing to report success. "
                f"Output:\n{stdout}"
            )
            _note_isis_error(_vtysh_first_error(stdout))
            return False

        if exit_code == 0:
            logger.info(f"[ISIS START] Successfully started ISIS for {device_name}")

            # Update database with ISIS status
            try:
                from .device_database import DeviceDatabase
                device_db = DeviceDatabase()
                
                update_data = {
                    'isis_running': True,
                    'isis_state': 'Starting',
                    'isis_established': False,  # Will be updated by monitor
                    'last_isis_check': datetime.now(timezone.utc).isoformat(),
                    'isis_manual_override': False,
                    'isis_manual_override_time': None
                }
                device_db.update_device(device_id, update_data)
                logger.info(f"[ISIS START] Updated ISIS status in database for device {device_name}")
            except Exception as e:
                logger.warning(f"[ISIS START] Failed to update ISIS status in database: {e}")
            
            return True
        else:
            logger.error(f"[ISIS START] Failed to start ISIS for {device_name}: exit_code={exit_code}")
            _note_isis_error(_vtysh_first_error(stdout) or f"vtysh exit code {exit_code}")
            return False
            
    except subprocess.TimeoutExpired:
        logger.error(f"[ISIS START] Timeout starting ISIS for {device_name}")
        return False
    except Exception as e:
        logger.error(f"[ISIS START] Error starting ISIS for {device_name}: {e}")
        _note_isis_error(e)
        return False

_CONTAINER_NOT_RUNNING = ("created", "restarting", "removing", "exited", "dead")


def _stop_isis_in_former_container(frr_manager: Any, device_id: str, device_name: Optional[str]) -> bool:
    """v0.5.428: a device has another container as a DHCP client. The old
    one goes on running when that is switched on or off, with IS-IS on the
    same interface under the same NET. Take IS-IS out there. False, with
    the reason noted, when it may still be running."""
    current = frr_manager._get_container_name(device_id, device_name)
    names = [frr_manager._get_container_name(device_id, device_name, dhcp_mode=mode)
             for mode in ("client", "static")]
    former = next((name for name in names if name != current), None)
    if former is None:
        return True
    try:
        container = frr_manager.client.containers.get(former)
    except docker.errors.NotFound:
        return True
    if container.status in _CONTAINER_NOT_RUNNING:
        return True
    try:
        from utils.frr_docker import _exec_run_with_timeout
        result = _exec_run_with_timeout(container, "vtysh -c 'show running-config'", timeout_sec=5)
        headers = _isis_running_interfaces(result.output) if result is not None and result.exit_code == 0 else None
        if headers is None:
            raise RuntimeError("running config not readable")
        config = result.output.decode() if isinstance(result.output, bytes) else str(result.output)
        routers = [line.strip() for line in config.splitlines() if re.match(r"router isis CORE( vrf \S+)?\s*$", line)]
        if not headers and not routers:
            return True
        logger.info(f"[ISIS STOP] Taking IS-IS out of {former}, which {device_name} ({device_id}) no longer uses")
        lines = ["configure terminal"]
        for header in headers:
            lines += [header, "no ip router isis CORE", "no ipv6 router isis CORE", "exit"]
        lines += [f"no {router}" for router in routers] + ["end", "write memory"]
        script = "\n".join(lines)
        result = container.exec_run(["bash", "-c", f"vtysh << 'EOF'\n{script}\nEOF"])
        output = result.output.decode() if isinstance(result.output, bytes) else str(result.output)
        if result.exit_code != 0 or _vtysh_output_has_error(output):
            raise RuntimeError(_vtysh_first_error(output) or f"vtysh exit code {result.exit_code}")
    except Exception as exc:
        logger.error(f"[ISIS STOP] Could not take IS-IS out of {former}: {exc}")
        _note_isis_error(f"{former}: {exc}")
        return False
    return True


def stop_isis_neighbor(device_id: str, device_name: str = None, container_id: str = None, isis_config: Dict[str, Any] = None, request: int = None) -> bool:
    """
    Stop ISIS on a device by removing ISIS configuration.
    Uses FRRDockerManager for consistency with configure_isis_neighbor.

    v0.5.417 (audit stream-FF8): public wrapper acquires the per-
    device lock, then dispatches to `_stop_isis_neighbor_locked`.

    Args:
        device_id: Device identifier
        device_name: Device name (optional, will be looked up if not provided)
        container_id: Docker container ID (optional, for backward compatibility)
        isis_config: ISIS configuration (optional)
        request: as in configure_isis_neighbor (optional)

    Returns:
        True if successful, False otherwise
    """
    with _isis_device_lock(device_id):
        _note_isis_error("")
        if isis_request_outdated(device_id, request, "stop"):
            logger.info(f"[ISIS STOP] Skipping {device_name} ({device_id}): a later request changed IS-IS meanwhile")
            return True
        return _isis_request_done(device_id, _stop_isis_neighbor_locked(
            device_id, device_name, container_id, isis_config), request, "stop")


def _stop_isis_neighbor_locked(device_id: str, device_name: str = None, container_id: str = None, isis_config: Dict[str, Any] = None) -> bool:
    """Locked body of stop_isis_neighbor. Never call directly — go
    through `stop_isis_neighbor` so the per-device lock is held for
    the whole vtysh session."""
    try:
        from utils.frr_docker import FRRDockerManager
        from utils.device_database import DeviceDatabase
        
        logger.info(f"[ISIS STOP] Stopping ISIS for device {device_name} ({device_id})")
        
        frr_manager = FRRDockerManager()
        former_stopped = _stop_isis_in_former_container(frr_manager, device_id, device_name)
        container_name = frr_manager._get_container_name(device_id, device_name)
        
        # Try to get container - if not found, skip ISIS cleanup and just update database
        # v0.5.428: same when it is not running. Nothing runs IS-IS then,
        # and start-frr.sh writes frr.conf anew from the template at every
        # start, so the saved CORE config is gone too. (A paused one
        # would go on with it.)
        try:
            container = frr_manager.client.containers.get(container_name)
            if container.status in _CONTAINER_NOT_RUNNING:
                container = None
        except docker.errors.NotFound:
            container = None
        if container is None:
            logger.info(f"[ISIS STOP] Container {container_name} not found or not running, skipping vtysh commands and updating database only")
            # Just update database to clear ISIS status
            try:
                device_db = DeviceDatabase()
                update_data = {
                    'isis_running': False,
                    'isis_state': 'Down',
                    'isis_established': False,
                    'isis_neighbors': None,
                    'isis_areas': None,
                    'isis_system_id': None,
                    'isis_net': None,
                    'isis_uptime': None,
                    'last_isis_check': datetime.now(timezone.utc).isoformat()
                }
                device_db.update_device(device_id, update_data)
                logger.info(f"[ISIS STOP] Updated ISIS status in database (no running container)")
            except Exception as db_error:
                logger.warning(f"[ISIS STOP] Failed to update database: {db_error}")
            return former_stopped  # No running container, consider ISIS cleanup complete
        
        # v0.5.428: a config without usable keys (missing, or only the
        # client's removal marker) means "use the stored one".
        device_data = None
        try:
            device_data = DeviceDatabase().get_device(device_id)
        except Exception as _db_exc:
            logger.warning(f"[ISIS STOP] device lookup failed: {_db_exc}")
        isis_config = isis_config_or_stored(isis_config, device_data)
        
        # Get interface and net from config if available
        interface = isis_config.get("interface")
        level = isis_config.get("level", "Level-2")

        # v0.5.417 (audit stream-FF2): probe VRF fail-closed. Same
        # rationale as start/configure — writing `no router isis`
        # into the wrong VRF is worse than a loud failure.
        try:
            _vrf_suffix = _isis_vrf_suffix(device_id)
        except IsisVrfProbeError as _vrf_exc:
            logger.error(f"[ISIS STOP] {_vrf_exc}")
            _note_isis_error(_vrf_exc)
            return False

        # v0.5.428: ask FRR which interfaces run IS-IS instead of
        # guessing. This covers `lo` (configure puts IS-IS there, stop
        # never removed it), a renamed port and an old VLAN, and makes
        # no stub `interface X` blocks.
        interfaces_to_clean = None
        try:
            from utils.frr_docker import _exec_run_with_timeout
            _rc = _exec_run_with_timeout(
                container, "vtysh -c 'show running-config'", timeout_sec=5)
            if _rc is not None and _rc.exit_code == 0:
                interfaces_to_clean = _isis_running_interfaces(_rc.output)
        except Exception as _rc_exc:
            logger.warning(f"[ISIS STOP] Could not read running config: {_rc_exc}")

        if interfaces_to_clean is None:
            # Running config unreadable: the interfaces configure and
            # start can have used (never a UI label, never `vlan0`).
            # v0.5.417 (audit stream-FF7): NEVER fall back to hardcoded
            # `vlan20`; with no name resolved the router-level teardown
            # (FF4) below still stops the isisd instance.
            _stored_if = _isis_config_dict((device_data or {}).get("isis_config")).get("interface")
            _names = [
                normalize_isis_interface(interface),
                normalize_isis_interface(_stored_if),
                # Older builds did run IS-IS on "vlan0" and stored that.
                "vlan0" if _stored_if == "vlan0" else "",
                resolve_isis_interface(isis_config, device_data),
                "lo",
            ]
            interfaces_to_clean = [f"interface {n}" for n in dict.fromkeys(_names) if n]
            logger.warning(
                f"[ISIS STOP] Running config of {device_name} ({device_id}) not "
                f"readable; cleaning {interfaces_to_clean}"
            )

        # Convert level to FRR format for removal
        level_map = {
            "Level-1": "level-1-only",
            "Level-2": "level-2-only",
            "Level-1-2": "level-1-2"
        }
        frr_level = level_map.get(level, "level-2-only")

        # Build ISIS removal commands - remove from interfaces first, then router
        vtysh_commands = [
            "configure terminal",
        ]
        # Remove from all target interfaces.
        # v0.5.428: these two lines are all it takes. Once both address
        # families are off FRR destroys the interface's whole isis
        # container (timers, metric, network type included), so any
        # `no isis <leaf>` after them fails YANG validation ("Mandatory
        # node area-tag instance does not exist") and made every stop
        # of a healthy device report failure.
        for _header in interfaces_to_clean:
            vtysh_commands.extend([
                _header,
                "no ip router isis CORE",
                "no ipv6 router isis CORE",
                "exit",
            ])
        # v0.5.417 (audit stream-FF4): actually stop ISIS.
        # Pre-fix `stop_isis_neighbor` only stripped the per-interface
        # `ip router isis CORE` lines and DELIBERATELY left `router
        # isis CORE`, `is-type`, and `net` intact — meaning isisd kept
        # running with a NET, kept originating LSPs, and any container
        # restart brought ISIS back up on any interface that had ever
        # been enabled and never explicitly cleared. Same class as
        # v0.5.403 BGP T3 and v0.5.416 OSPF EE3. Issue the full
        # `no router isis CORE` (with VRF suffix) so the instance is
        # actually torn down.
        vtysh_commands.append(f"no router isis CORE{_vrf_suffix}")
        # Persist so container restart doesn't resurrect the config.
        vtysh_commands.extend([
            "end",
            "write memory",
        ])

        # Execute commands using here document
        config_commands = "\n".join(vtysh_commands)
        exec_cmd = f"vtysh << 'EOF'\n{config_commands}\nEOF"
        logger.info(f"[ISIS STOP] Executing ISIS removal commands on container {container_name}")
        logger.debug(f"[ISIS STOP] Commands: {vtysh_commands}")

        result = container.exec_run(["bash", "-c", exec_cmd])
        logger.info(f"[ISIS STOP] Command exit code: {result.exit_code}")
        _stop_output = result.output.decode() if isinstance(result.output, (bytes, bytearray)) else str(result.output)
        logger.info(f"[ISIS STOP] Command output: {_stop_output}")

        if result.exit_code != 0:
            logger.error(f"[ISIS STOP] Command failed: {_stop_output}")
            _note_isis_error(_vtysh_first_error(_stop_output) or f"vtysh exit code {result.exit_code}")
            return False

        # v0.5.417 (audit stream-FF3): vtysh returns rc=0 even when
        # it rejects individual lines; scan output for `%` markers.
        if _vtysh_output_has_error(_stop_output):
            logger.error(
                f"[ISIS STOP] vtysh output for {device_name} contained "
                f"error markers despite rc=0; refusing to report success. "
                f"Output:\n{_stop_output}"
            )
            _note_isis_error(_vtysh_first_error(_stop_output))
            return False
            
        # Update database with ISIS status - clear ISIS config and status
        try:
            device_db = DeviceDatabase()
            update_data = {
                'isis_running': False,
                'isis_state': 'Down',
                'isis_established': False,
                'isis_neighbors': None,
                'isis_areas': None,
                'isis_system_id': None,
                'isis_net': None,
                'isis_uptime': None,
                'last_isis_check': datetime.now(timezone.utc).isoformat(),
                'isis_manual_override': False,
                'isis_manual_override_time': None
            }
            device_db.update_device(device_id, update_data)
            logger.info(f"[ISIS STOP] Updated ISIS status in database for device {device_name}")
            logger.info(f"[ISIS STOP] Cleared ISIS status fields in database for device {device_name}")
        except Exception as e:
            logger.warning(f"[ISIS STOP] Failed to update ISIS status in database: {e}")
        
        logger.info(f"[ISIS STOP] ✅ Successfully stopped ISIS for {device_name}")
        return former_stopped
            
    except Exception as e:
        logger.error(f"[ISIS STOP] Error stopping ISIS: {e}")
        _note_isis_error(e)
        import traceback
        logger.error(f"[ISIS STOP] Traceback: {traceback.format_exc()}")
        return False

def get_isis_neighbor_uptime(container_id: str, neighbor_system_id: str) -> Optional[str]:
    """
    Get ISIS neighbor uptime from FRR container.
    
    Args:
        container_id: Docker container ID
        neighbor_system_id: ISIS neighbor system ID
        
    Returns:
        Uptime string or None if not found
    """
    try:
        import subprocess
        
        # Get ISIS neighbor details
        cmd = f"docker exec {container_id} vtysh -c 'sh isis nei det json'"
        result = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=10)
        
        if result.returncode == 0 and result.stdout.strip():
            try:
                neighbor_data = json.loads(result.stdout.strip())
                
                areas = neighbor_data.get("areas", [])
                for area in areas:
                    circuits = area.get("circuits", [])
                    for circuit in circuits:
                        adj_info = circuit.get("adj", "")
                        if adj_info == neighbor_system_id:
                            interface_info = circuit.get("interface", {})
                            return interface_info.get("last-ago", "")
                            
            except json.JSONDecodeError:
                pass
        
        return None
        
    except Exception as e:
        logger.warning(f"[ISIS] Error getting neighbor uptime: {e}")
        return None

