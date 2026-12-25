"""Sanity checks of the devices that a server has.

A device is a row of the server's database (device_name, interface,
ipv4_address, ...) or a device of the client ("Device Name", "Interface",
"IPv4", ...): the checks know both names.

They name what would otherwise be searched for: BGP without a remote ASN,
VXLAN without a remote VTEP, two devices with the same IPv4.

Pure-function design: each ``check_*`` takes a device dict (and, for
cross-device checks, a list of all devices in the deployment) and
returns ``List[Finding]``. ``check_all_devices`` aggregates everything
into one report, for /api/preflight/check and the bar above the devices.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

from utils.vxlan import tunnels_of


# Severity vocabulary kept small + stable so the GUI can render a
# consistent icon set for each level.
LEVEL_ERROR   = "error"
LEVEL_WARNING = "warning"


def _finding(level: str, code: str, message: str,
             device_name: Optional[str] = None,
             interface: Optional[str] = None) -> Dict[str, Any]:
    """One record in a preflight report.

    `code` is a short stable identifier (used by the GUI for filtering
    / tests for matching) — `message` is the human-readable text.
    `device_name` + `interface` are echoed so a single aggregated
    report can be sorted / grouped.
    """
    out: Dict[str, Any] = {"level": level, "code": code, "message": message}
    if device_name is not None:
        out["device_name"] = device_name
    if interface is not None:
        out["interface"] = interface
    return out


def _strip_cidr(ip: str) -> str:
    """``10.0.0.1/24`` → ``10.0.0.1``; tolerates already-bare addresses
    and falsy input."""
    if not ip:
        return ""
    return ip.split("/", 1)[0].strip()


def _device_label(device: Dict[str, Any]) -> str:
    """Human-readable identifier for a device — used in messages."""
    return (device.get("Device Name") or device.get("device_name")
            or device.get("device_id") or "(unnamed)")


def _interface_label(device: Dict[str, Any]) -> Optional[str]:
    return device.get("Interface") or device.get("interface")


def _ipv4(device: Dict[str, Any]) -> str:
    return _strip_cidr(device.get("IPv4") or device.get("ipv4_address") or device.get("ipv4") or "")


def _protocol(device: Dict[str, Any], *labels: str) -> Optional[Dict[str, Any]]:
    """The config of a protocol, {} when it is missing. None when the device
    does not have the protocol, or Apply is about to remove it.

    ``protocols`` is a list, a comma-separated text, or in old sessions
    {label: config}. v0.5.428: IS-IS has two labels, and with "ISIS" (from an
    older server) the device was not checked."""
    protocols = device.get("protocols") or []
    if isinstance(protocols, str):
        protocols = [p.strip() for p in protocols.split(",")]
    label = next((label for label in labels if label in protocols), None)
    if label is None:
        return None
    keys = {"BGP": ("bgp_config",), "OSPF": ("ospf_config",)}.get(label, ("isis_config", "is_is_config"))
    config = next((device[key] for key in keys if device.get(key)), None)
    if not config and isinstance(protocols, dict):
        config = protocols[label]
    config = config if isinstance(config, dict) else {}
    return None if config.get("_marked_for_removal") else config


# ──────────────────────────────────────────────────── single-device checks
def check_bgp_has_remote_asn(device: Dict[str, Any]) -> List[Dict[str, Any]]:
    """BGP enabled but bgp_config.bgp_remote_asn is missing → no session
    will ever form. Error-level (Apply will succeed but BGP stays
    Active forever)."""
    bgp = _protocol(device, "BGP")
    if bgp is None:
        return []
    if not bgp.get("bgp_remote_asn"):
        return [_finding(
            LEVEL_ERROR, "BGP_NO_REMOTE_ASN",
            "BGP has no remote AS number, so no session comes up.",
            device_name=_device_label(device),
            interface=_interface_label(device),
        )]
    return []


def check_bgp_has_loopback(device: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The router ID is the Loopback IPv4, or else the IPv4 address of the
    device. A device without both gets its address by DHCP, and the router ID
    changes with it."""
    if _protocol(device, "BGP") is None or _ipv4(device):
        return []
    loopback = (device.get("Loopback IPv4") or
                device.get("loopback_ipv4") or "")
    if not _strip_cidr(loopback):
        return [_finding(
            LEVEL_WARNING, "BGP_NO_LOOPBACK",
            "BGP has neither a Loopback IPv4 nor a fixed IPv4 address, so its "
            "router ID can change. Set a Loopback IPv4.",
            device_name=_device_label(device),
            interface=_interface_label(device),
        )]
    return []


def check_vxlan_has_required_fields(device: Dict[str, Any]) -> List[Dict[str, Any]]:
    """A tunnel needs an address here and at least one on the other side."""
    vxlan = device.get("vxlan_config")
    # A device without VXLAN has {"enabled": False, "vni": None, ...}. That is
    # also stored for a tunnel that lacks something, but the device has VXLAN.
    off = isinstance(vxlan, dict) and vxlan.get("enabled") is False
    if not vxlan or (off and "VXLAN" not in str(device.get("protocols") or "")):
        return []
    tunnels = tunnels_of(vxlan)
    if not tunnels:
        return [_finding(
            LEVEL_WARNING, "VXLAN_EMPTY",
            "VXLAN is on, but no tunnel has a VNI.",
            device_name=_device_label(device),
            interface=_interface_label(device),
        )]
    findings = []
    for t in tunnels:
        missing = [name for name, value in
                   (("local address", t.get("local_ip")),
                    ("remote address", t.get("remote_peers") or t.get("remote_ip")))
                   if not value]
        if missing:
            findings.append(_finding(
                LEVEL_ERROR, "VXLAN_MISSING_FIELDS",
                f"The tunnel with VNI {t['vni']} has no "
                f"{' and no '.join(missing)}, so it does not come up.",
                device_name=_device_label(device),
                interface=_interface_label(device),
            ))
    return findings


def check_isis_has_area(device: Dict[str, Any]) -> List[Dict[str, Any]]:
    """IS-IS without ``area_id`` → ``periodic_isis_status_check``
    silently auto-stops monitoring (see ``utils/devices_tab_isis.py``
    has_real_isis_config). Surface it explicitly."""
    isis = _protocol(device, "IS-IS", "ISIS")
    if isis is None:
        return []
    if not isis.get("area_id"):
        return [_finding(
            LEVEL_WARNING, "ISIS_NO_AREA",
            "IS-IS has no area, so no adjacency forms.",
            device_name=_device_label(device),
            interface=_interface_label(device),
        )]
    return []


def check_ospf_has_area(device: Dict[str, Any]) -> List[Dict[str, Any]]:
    """OSPF without an area_id usually fails silently — FRR rejects the
    config and the adjacency never forms."""
    ospf = _protocol(device, "OSPF")
    if ospf is None:
        return []
    if not any(ospf.get(key) for key in ("area_id", "area_id_ipv4", "area_id_ipv6")):
        return [_finding(
            LEVEL_WARNING, "OSPF_NO_AREA",
            "OSPF has no area.",
            device_name=_device_label(device),
            interface=_interface_label(device),
        )]
    return []


# ──────────────────────────────────────────────────── cross-device checks
def check_duplicate_ipv4(device: Dict[str, Any],
                         other_devices: Iterable[Dict[str, Any]]
                         ) -> List[Dict[str, Any]]:
    """Two devices in the same network with the same IPv4. The same address
    on another port or VLAN is fine: each device has routes of its own."""
    def network(d):
        return _ipv4(d), _interface_label(d), str(d.get("VLAN") or d.get("vlan") or "0")

    my_ip = _ipv4(device)
    if not my_ip:
        return []
    me_label = _device_label(device)
    me = device.get("device_id") or me_label
    collisions = [_device_label(od) for od in other_devices
                  if od is not device and (od.get("device_id") or _device_label(od)) != me
                  and network(od) == network(device)]
    if not collisions:
        return []
    return [_finding(
        LEVEL_ERROR, "DUPLICATE_IPV4",
        f"IPv4 {my_ip} is also on: {', '.join(sorted(collisions))}, in the "
        f"same network. Only one of them can use it.",
        device_name=me_label,
        interface=_interface_label(device),
    )]


# ─────────────────────────────────────────────────────────── aggregator
# Order = the order findings will appear in the report; single-device
# checks first so the cross-device section reads as "and also".
_SINGLE_DEVICE_CHECKS = (
    check_bgp_has_remote_asn,
    check_bgp_has_loopback,
    check_vxlan_has_required_fields,
    check_ospf_has_area,
    check_isis_has_area,
)

_CROSS_DEVICE_CHECKS = (
    check_duplicate_ipv4,
)


def check_all_devices(devices: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Run every check against every device and return an aggregated
    report ready for ``jsonify``.

    Result shape:
      ``{"summary": {"error": n, "warning": n, "ok": n_devices_clean},
         "findings": [<finding>, ...],
         "by_device": {device_name: [<finding>, ...]}}``

    The summary lets the GUI render a quick badge ("3 errors, 2 warnings");
    `findings` is the flat list for a flat panel; `by_device` is for
    grouping in a table.
    """
    findings: List[Dict[str, Any]] = []
    for d in devices:
        for chk in _SINGLE_DEVICE_CHECKS:
            findings.extend(chk(d))
        for chk in _CROSS_DEVICE_CHECKS:
            findings.extend(chk(d, devices))

    by_device: Dict[str, List[Dict[str, Any]]] = {}
    for f in findings:
        by_device.setdefault(f.get("device_name", "(unknown)"), []).append(f)

    errors   = sum(1 for f in findings if f["level"] == LEVEL_ERROR)
    warnings = sum(1 for f in findings if f["level"] == LEVEL_WARNING)
    clean_devices = sum(1 for d in devices
                        if _device_label(d) not in by_device)

    return {
        "summary": {
            "error":   errors,
            "warning": warnings,
            "ok":      clean_devices,
            "total":   len(devices),
        },
        "findings":  findings,
        "by_device": by_device,
    }
