"""
VXLAN lifecycle utilities for OSTG.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import ipaddress
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


def _is_plausible_vtep_ip(candidate: Optional[str],
                          *, local_ip: Optional[str] = None) -> bool:
    """v0.5.263 (audit VXLAN-8): return True iff ``candidate`` is a
    plausible remote VTEP IP.

    Pre-fix the sibling check at 9 call sites was
    ``candidate.startswith(('192.', '10.', '172.'))`` — an accidental
    allowlist that (a) REJECTED legitimate deployments: CGNAT
    (100.64.0.0/10), public unicast VTEPs, link-local (169.254/16);
    and (b) ACCEPTED `172.0.0.0/8` and `172.32.0.0`+ which aren't
    RFC 1918. Any operator on those address ranges silently fell
    back to `remote_ip` for FDB and the tunnel pointed at the wrong
    VTEP.

    Instead: reject only the truly-invalid cases — empty, `0.0.0.0`,
    loopback (127/8), IPv6 loopback (::1), all-nodes/multicast, and
    the LOCAL VTEP (the box we're on). Everything else is a
    plausible remote.
    """
    if not candidate:
        return False
    s = str(candidate).strip()
    if not s or s in ("0.0.0.0", "::", "::0"):
        return False
    if local_ip and s == str(local_ip).strip():
        return False
    try:
        ip = ipaddress.ip_address(s)
    except (ValueError, TypeError):
        return False
    # Explicitly bad address classes.
    if ip.is_loopback or ip.is_multicast or ip.is_unspecified:
        return False
    return True


def normalize_config(raw_config: Any) -> Dict[str, Any]:
    """Return a normalized VXLAN configuration dictionary."""
    if not raw_config:
        return {}

    config: Dict[str, Any]
    try:
        if isinstance(raw_config, str):
            config = json.loads(raw_config) if raw_config else {}
            if isinstance(config, str):
                config = json.loads(config)
        elif isinstance(raw_config, dict):
            config = dict(raw_config)
        else:
            config = {}
    except (json.JSONDecodeError, TypeError):
        logger.debug("[VXLAN] Failed to parse raw config %s", raw_config)
        config = {}

    if not isinstance(config, dict):
        return {}

    def _clean(value: Any) -> str:
        return str(value).strip() if value is not None else ""

    vni = config.get("vni") or config.get("vxlan_id")
    try:
        config["vni"] = int(vni) if vni is not None else None
    except (TypeError, ValueError):
        config["vni"] = None

    remote_values = (
        config.get("remote_peers")
        or config.get("remote_endpoints")
        or config.get("remote")
        or []
    )
    remote_peers: List[str] = []
    if isinstance(remote_values, str):
        remote_peers = [token.strip() for token in remote_values.replace(";", ",").split(",") if token.strip()]
    elif isinstance(remote_values, (list, tuple, set)):
        remote_peers = [_clean(token) for token in remote_values if _clean(token)]
    elif remote_values:
        token = _clean(remote_values)
        if token:
            remote_peers = [token]
    config["remote_peers"] = remote_peers

    config["local_ip"] = _clean(config.get("local_ip") or config.get("vxlan_local_ip") or config.get("source_ip"))
    config["underlay_interface"] = _clean(config.get("underlay_interface") or config.get("vxlan_underlay") or config.get("interface"))
    config["overlay_interface"] = _clean(config.get("overlay_interface") or config.get("vxlan_overlay"))
    config["vxlan_interface"] = _clean(config.get("vxlan_interface"))
    
    # Bridge SVI IP/subnet configuration (separate from VTEP/loopback IP)
    # This allows bridge to use a different subnet than the loopback/VTEP IPs
    config["bridge_svi_ip"] = _clean(config.get("bridge_svi_ip") or config.get("vxlan_bridge_svi_ip") or config.get("bridge_ip"))
    config["bridge_svi_subnet"] = _clean(config.get("bridge_svi_subnet") or config.get("vxlan_bridge_subnet") or config.get("bridge_subnet"))
    
    # VLAN ID for VLAN-aware VXLAN (maps VLAN to VNI)
    vlan_id = config.get("vlan_id") or config.get("vxlan_vlan_id")
    try:
        config["vlan_id"] = int(vlan_id) if vlan_id is not None and str(vlan_id).strip() else None
    except (TypeError, ValueError):
        config["vlan_id"] = None

    udp_port = config.get("udp_port") or config.get("vxlan_udp_port")
    try:
        config["udp_port"] = int(udp_port) if udp_port is not None else 4789
    except (TypeError, ValueError):
        config["udp_port"] = 4789

    config["enabled"] = bool(config.get("enabled", True) and config.get("vni"))
    return config


def validate_config(config: Dict[str, Any]) -> List[str]:
    """Return a list of validation errors for the VXLAN config."""
    errors: List[str] = []
    if not config:
        return errors
    if not config.get("vni"):
        errors.append("VXLAN VNI is required")
    if not config.get("local_ip"):
        errors.append("VXLAN local endpoint (source IP) is required")
    remote_peers = config.get("remote_peers") or []
    if not remote_peers:
        errors.append("At least one remote VXLAN endpoint is required")
    if not config.get("underlay_interface"):
        errors.append("Underlay interface is required for VXLAN")
    return errors


def _pick_unique_vxlan_iface(vni: Any, device_id: str,
                             existing_name: Optional[str] = None) -> str:
    """v0.5.373 (audit vxlan-iface-name-truncation-collision):
    build a unique VXLAN interface name in the IFNAMSIZ (15-char)
    limit, avoiding collisions with interfaces already on the
    host. Pre-fix the name was `vx{vni}-{device_id[:6]}` then
    silently truncated to 15 chars — two devices with adjacent
    UUIDs could produce the same truncated name, and
    `_interface_exists(iface)` returning True was treated as
    "safe to reuse" (silent-wrong: we'd manage a peer device's
    interface).

    Priority:
      1. Explicit `existing_name` (persisted from a prior
         successful create) — return unchanged so we manage the
         same interface we did before.
      2. Hash-derived preferred name (matches pre-fix behavior
         for one-device labs, minimal migration surprise).
      3. On collision, extend seed / rotate first char / try
         numeric suffix until we find a name that isn't taken.
      4. Last-resort: incrementing numeric suffix `vx{vni}-N`.

    Returns the first name found that is BOTH ≤ 15 chars AND
    not currently present on the host as an interface."""
    if existing_name and _interface_exists(existing_name):
        return existing_name
    if existing_name:
        # Persisted name is not on the wire (fresh boot, cleanup
        # removed it, etc.) — reuse it so state converges.
        return existing_name

    _seed = str(device_id or "").replace("-", "")
    _vni = str(vni)
    _base = f"vx{_vni}-"
    _seed_len_max = 15 - len(_base)  # remaining chars for seed
    if _seed_len_max < 1:
        # Extremely wide VNI (>= 10 digits) leaves no room for
        # a device-id seed; fall through to numeric-suffix path.
        _candidates: List[str] = []
    else:
        _candidates = []
        # 1. Original 6-char seed (backward-compat).
        _candidates.append(_base + _seed[:min(6, _seed_len_max)])
        # 2. Extend seed by one at a time (up to _seed_len_max)
        #    so a 6-char collision resolves to 7, then 8, etc.
        for _n in range(min(7, _seed_len_max),
                        _seed_len_max + 1):
            _candidates.append(_base + _seed[:_n])
        # 3. Rotate the seed by half its length as a last hash-
        #    style attempt (still deterministic per device).
        if _seed_len_max >= 4 and len(_seed) > _seed_len_max:
            _rot = (_seed[_seed_len_max // 2:] + _seed[:_seed_len_max // 2])
            _candidates.append(_base + _rot[:_seed_len_max])

    for _name in _candidates:
        if len(_name) <= 15 and not _interface_exists(_name):
            return _name

    # Last-resort: numeric suffix. Try vxN, vxN-2, vxN-3, ... up
    # to a bounded max so a truly saturated host doesn't spin
    # forever.
    for _i in range(2, 100):
        _name = f"{_base}{_i}"
        if len(_name) > 15:
            _name = _name[:15]
        if not _interface_exists(_name):
            return _name

    # If we get here we've tried ~100 candidates. Return the
    # original 6-char form so the caller's error path (which
    # already handles "A VXLAN device with the specified VNI
    # already exists") kicks in — better than looping.
    return (_base + _seed[:6])[:15]


def _remote_in_local_subnet(local_ip: str, remote_ip: str, prefix_len: Any) -> bool:
    """Return True if remote_ip resides in the same subnet as local_ip/prefix."""
    try:
        prefix = int(prefix_len)
        network = ipaddress.ip_network(f"{local_ip}/{prefix}", strict=False)
        return ipaddress.ip_address(remote_ip) in network
    except Exception:
        return False


def _names_of_the_server(device_id: str, config: Dict[str, Any]) -> List[str]:
    """Which of the names that this tunnel makes and deletes are the server's
    own way in. The containers use the server's network, so a tunnel with the
    number of the management VLAN would take that one over."""
    from utils.frr_docker import is_the_servers
    vni, vlan_id = config.get("vni"), config.get("vlan_id")
    names = [config.get("vxlan_interface"), vni and f"br{vni}",
             vni and f"veth{vni}", vlan_id and f"vlan{vlan_id}"]
    return [name for name in names if name and is_the_servers(name, device_id)]


def ensure_vxlan_interface(
    device_id: str,
    device_name: str,
    vxlan_config: Dict[str, Any],
    *,
    container_name: Optional[str] = None,
    frr_manager: Any = None,
) -> Dict[str, Any]:
    """Create or update the VXLAN interface (via FRR when available, otherwise on the host)."""
    config = normalize_config(vxlan_config)
    if not config or not config.get("enabled"):
        return {"success": False, "error": "VXLAN disabled"}

    errors = validate_config(config)
    if errors:
        return {"success": False, "error": errors[0]}

    vni = config["vni"]
    remote_peers = config.get("remote_peers") or []
    local_ip = config.get("local_ip")
    underlay = config.get("underlay_interface")
    udp_port = config.get("udp_port", 4789)

    if not remote_peers:
        return {"success": False, "error": "At least one remote endpoint is required"}
    if not local_ip:
        return {"success": False, "error": "Local endpoint is required"}
    if not underlay:
        return {"success": False, "error": "Underlay interface is required"}
    taken = _names_of_the_server(device_id, config)
    if taken:
        return {"success": False, "error": (
            f"the server itself is reached over {taken[0]}. Use another "
            f"VNI, VLAN or interface name")}

    if container_name and frr_manager:
        # Configure inside container using iproute2 (FRR 10 no longer exposes 'vxlan id' under interface)
        # v0.5.373 (audit vxlan-iface-name-truncation-collision):
        # pick an actually-unique name — see _pick_unique_vxlan_iface.
        vxlan_iface = _pick_unique_vxlan_iface(
            vni, device_id,
            existing_name=config.get("vxlan_interface"),
        )
        config["vxlan_interface"] = vxlan_iface
        remote_ip = remote_peers[0]
        try:
            _ensure_vxlan_in_container_iproute(
                container_name=container_name,
                frr_manager=frr_manager,
                iface=vxlan_iface,
                vni=vni,
                local_ip=local_ip,
                remote_ip=remote_ip,
                underlay=underlay,
                udp_port=udp_port,
                vxlan_config=config,  # Pass full config for VLAN-aware support
            )
            logger.info(
                "[VXLAN] Configured VXLAN %s in container %s (vni=%s, remote=%s, underlay=%s)",
                vxlan_iface, container_name, vni, remote_ip, underlay
            )
            return {"success": True, "interface": vxlan_iface, "config": config}
        except Exception as exc:
            msg = str(exc)
            # Automatic fallback: If kernel/container reports an existing VXLAN with same VNI,
            # try host-level ensure instead of failing outright.
            if "A VXLAN device with the specified VNI already exists" in msg or "File exists" in msg:
                logger.warning("[VXLAN] Container reported existing VXLAN VNI, falling back to host ensure: %s", msg)
                # continue to host fallback below
            else:
                logger.error("[VXLAN] Failed to configure VXLAN in container: %s", msg)
                return {"success": False, "error": msg}

    # Host-level fallback (legacy path)
    # v0.5.373 (audit vxlan-iface-name-truncation-collision): use
    # the unique-name picker instead of the pre-fix static hash-
    # then-truncate. The helper checks _interface_exists and
    # rotates the seed until it finds a genuinely free name.
    vxlan_iface = _pick_unique_vxlan_iface(
        vni, device_id,
        existing_name=config.get("vxlan_interface"),
    )
    config["vxlan_interface"] = vxlan_iface
    remote_ip = remote_peers[0]

    try:
        if not _interface_exists(vxlan_iface):
            base_cmd = [
                "ip",
                "link",
                "add",
                vxlan_iface,
                "type",
                "vxlan",
                "id",
                str(vni),
                "local",
                local_ip,
                "remote",
                remote_ip,
                "dev",
                underlay,
                "dstport",
                str(udp_port),
            ]

            def _add_iface(cmd: List[str]) -> bool:
                try:
                    _run(cmd)
                    return True
                except subprocess.CalledProcessError as exc_inner:
                    stderr_inner = (exc_inner.stderr or "").strip()
                    if "File exists" in stderr_inner:
                        logger.warning("[VXLAN] %s already exists, deleting stray interface and retrying", vxlan_iface)
                        _safe_delete_interface(vxlan_iface)
                        _run(cmd)
                        return True
                    if "A VXLAN device with the specified VNI already exists" in stderr_inner:
                        conflicts = _find_vxlan_interfaces_by_vni(vni, local_ip, remote_ip, underlay, udp_port)
                        if not conflicts:
                            logger.warning(
                                "[VXLAN] Kernel reported existing VXLAN for vni=%s but none detected via ip link",
                                vni,
                            )
                        for conflict_iface in conflicts:
                            if conflict_iface == vxlan_iface:
                                logger.warning(
                                    "[VXLAN] Removing stale VXLAN interface %s before recreation", conflict_iface
                                )
                            else:
                                logger.warning(
                                    "[VXLAN] Removing conflicting VXLAN interface %s (same vni=%s)",
                                    conflict_iface,
                                    vni,
                                )
                            _safe_delete_interface(conflict_iface)
                        _run(cmd)
                        return True
                    raise

            # CRITICAL: Do NOT use 'nolearning' flag - MAC learning is required for L2 VNI detection
            # FRR needs to see MAC addresses learned on the bridge to recognize the VNI as L2
            # and generate Type-2 EVPN routes. The 'nolearning' flag prevents this.
            try:
                # Try without nolearning first (enable MAC learning)
                _add_iface(base_cmd)
                logger.info("[VXLAN] Created VXLAN interface %s with MAC learning enabled (required for L2 VNI)", vxlan_iface)
            except subprocess.CalledProcessError as exc:
                stderr = (exc.stderr or "").strip()
                logger.error("[VXLAN] Failed to add interface %s: %s", vxlan_iface, stderr or exc)
                raise

            logger.info(
                "[VXLAN] Created interface %s (vni=%s, remote=%s, underlay=%s)",
                vxlan_iface,
                vni,
                remote_ip,
                underlay,
            )

        _run(["ip", "link", "set", vxlan_iface, "up"])
        logger.info("[VXLAN] Interface %s is up", vxlan_iface)
        return {"success": True, "interface": vxlan_iface, "config": config}
    except subprocess.CalledProcessError as exc:
        logger.error("[VXLAN] Failed to ensure interface %s: %s", vxlan_iface, exc)
        return {"success": False, "error": exc.stderr.strip() if exc.stderr else str(exc)}
    except Exception as exc:
        logger.error("[VXLAN] Unexpected error ensuring %s: %s", vxlan_iface, exc, exc_info=True)
        return {"success": False, "error": str(exc)}


def tear_down_vxlan_interface(
    device_id: str,
    vxlan_config: Dict[str, Any],
    *,
    container_name: Optional[str] = None,
    frr_manager: Any = None,
) -> bool:
    """Remove the VXLAN interface, bridge, associated veth interfaces, and VLAN-to-VNI mapping."""
    config = normalize_config(vxlan_config)
    iface = config.get("vxlan_interface")
    vni = config.get("vni")
    vlan_id = config.get("vlan_id")
    kept = _names_of_the_server(device_id, config)
    if kept:
        logger.error("[VXLAN CLEANUP] %s stays: the server is reached over it",
                     ", ".join(kept))
        iface = None if iface in kept else iface
        vlan_id = None if f"vlan{vlan_id}" in kept else vlan_id

    if not iface and vni:
        # Interface name format: vx{vni}-{device_id_prefix}
        # e.g., vx5000-35f9e0 (where 35f9e0 is first 6 chars of device_id without dashes)
        ifname_seed = device_id.replace("-", "")[:6]
        iface = f"vx{vni}-{ifname_seed}" if vni else None
    
    # Bridge name format: br{vni} (e.g., br5000)
    bridge_name = f"br{vni}" if vni else None
    if bridge_name in kept:
        bridge_name = None
    
    if container_name and frr_manager:
        try:
            # Step 0: Remove VLAN-to-VNI mapping from FRR (if VLAN-aware mode was configured)
            if vlan_id and vni:
                try:
                    _run_vtysh(frr_manager, container_name, [
                        "configure terminal",
                        f"no vxlan vlan {vlan_id} vni {vni}",
                        "exit",
                        "write"
                    ])
                    logger.info("[VXLAN CLEANUP] Removed VLAN-to-VNI mapping: VLAN %s → VNI %s from FRR", vlan_id, vni)
                except Exception as vlan_vni_remove_exc:
                    # Mapping might not exist, which is fine
                    error_msg = str(vlan_vni_remove_exc).lower()
                    if "not found" in error_msg or "does not exist" in error_msg or "no such" in error_msg:
                        logger.debug("[VXLAN CLEANUP] VLAN-to-VNI mapping VLAN %s → VNI %s does not exist in FRR", vlan_id, vni)
                    else:
                        logger.warning("[VXLAN CLEANUP] Failed to remove VLAN-to-VNI mapping from FRR: %s", vlan_vni_remove_exc)
            
            # Step 1: Remove VXLAN interface from bridge (if attached)
            if iface:
                try:
                    _container_ip(frr_manager, container_name, ["ip", "link", "set", iface, "nomaster"])
                    logger.debug("[VXLAN CLEANUP] Removed VXLAN interface %s from bridge", iface)
                except Exception:
                    pass
            
            # Step 2: Remove all veth interfaces from bridge
            # Find all veth interfaces attached to the bridge
            if bridge_name:
                try:
                    # Get list of interfaces in the bridge using bridge command
                    result = frr_manager.client.containers.get(container_name).exec_run(
                        ["bridge", "link", "show", "master", bridge_name]
                    )
                    veth_interfaces = []
                    if result.exit_code == 0:
                        output = result.output.decode("utf-8", errors="ignore") if isinstance(result.output, bytes) else str(result.output)
                        # Parse bridge link output to find veth interfaces
                        import re
                        for line in output.split('\n'):
                            if 'veth' in line.lower():
                                # Extract interface name (format: "NNN: vethA@vethB: ..." or "vethA@vethB")
                                match = re.search(r':\s+([^:@\s]+)', line) or re.search(r'\b(veth[^:@\s]+)', line)
                                if match:
                                    veth_iface = match.group(1)
                                    # Extract base name if it's in format "vethA@vethB"
                                    if '@' in veth_iface:
                                        veth_iface = veth_iface.split('@')[0]
                                    if veth_iface not in veth_interfaces:
                                        veth_interfaces.append(veth_iface)
                    
                    # Also check using ip link show master
                    result2 = frr_manager.client.containers.get(container_name).exec_run(
                        ["ip", "link", "show", "master", bridge_name]
                    )
                    if result2.exit_code == 0:
                        output2 = result2.output.decode("utf-8", errors="ignore") if isinstance(result2.output, bytes) else str(result2.output)
                        import re
                        for line in output2.split('\n'):
                            if ':' in line and 'veth' in line.lower():
                                # Extract interface name (format: "NNN: ifname@peer: ...")
                                match = re.search(r':\s+([^:@\s]+)', line)
                                if match:
                                    veth_iface = match.group(1)
                                    # Extract base name if it's in format "vethA@vethB"
                                    if '@' in veth_iface:
                                        veth_iface = veth_iface.split('@')[0]
                                    if veth_iface not in veth_interfaces:
                                        veth_interfaces.append(veth_iface)
                    
                    # Remove all found veth interfaces
                    for veth_iface in veth_interfaces:
                        if veth_iface in kept:
                            continue
                        try:
                            # Remove from bridge first
                            _container_ip(frr_manager, container_name, ["ip", "link", "set", veth_iface, "nomaster"])
                            logger.debug("[VXLAN CLEANUP] Removed veth interface %s from bridge", veth_iface)
                            # Delete the veth interface
                            _container_ip(frr_manager, container_name, ["ip", "link", "del", veth_iface])
                            logger.info("[VXLAN CLEANUP] Deleted veth interface %s", veth_iface)
                        except Exception as veth_exc:
                            error_msg = str(veth_exc).lower()
                            if "cannot find device" in error_msg or "does not exist" in error_msg:
                                logger.debug("[VXLAN CLEANUP] Veth interface %s already removed", veth_iface)
                            else:
                                logger.debug("[VXLAN CLEANUP] Failed to remove veth %s: %s", veth_iface, veth_exc)
                except Exception as veth_scan_exc:
                    logger.debug("[VXLAN CLEANUP] Failed to scan for veth interfaces: %s", veth_scan_exc)
            
            # Step 3: Remove VXLAN interface
            if iface:
                try:
                    _container_ip(frr_manager, container_name, ["ip", "link", "set", iface, "down"])
                except Exception:
                    pass
                try:
                    _container_ip(frr_manager, container_name, ["ip", "link", "del", iface])
                    logger.info("[VXLAN CLEANUP] Removed container VXLAN interface %s (%s)", iface, container_name)
                except Exception as exc:
                    logger.warning("[VXLAN CLEANUP] Failed to remove container VXLAN interface %s: %s", iface, exc)
            
            # Step 4: Remove bridge (this will fail if there are still interfaces attached, which is fine)
            if bridge_name:
                try:
                    # Check if bridge exists first
                    bridge_exists = _container_ip_exists(frr_manager, container_name, bridge_name)
                    if not bridge_exists:
                        logger.debug("[VXLAN CLEANUP] Bridge %s does not exist, skipping removal", bridge_name)
                    else:
                        # First, bring bridge down
                        try:
                            _container_ip(frr_manager, container_name, ["ip", "link", "set", bridge_name, "down"])
                            logger.debug("[VXLAN CLEANUP] Brought bridge %s down", bridge_name)
                        except Exception as down_exc:
                            logger.debug("[VXLAN CLEANUP] Failed to bring bridge %s down: %s", bridge_name, down_exc)
                        
                        # Remove all remaining interfaces from bridge (safety check)
                        try:
                            result = frr_manager.client.containers.get(container_name).exec_run(
                                ["ip", "link", "show", "master", bridge_name]
                            )
                            if result.exit_code == 0:
                                output = result.output.decode("utf-8", errors="ignore") if isinstance(result.output, bytes) else str(result.output)
                                import re
                                for line in output.split('\n'):
                                    if ':' in line:
                                        match = re.search(r':\s+([^:@\s]+)', line)
                                        if match:
                                            remaining_iface = match.group(1)
                                            if remaining_iface and remaining_iface != bridge_name:
                                                try:
                                                    _container_ip(frr_manager, container_name, ["ip", "link", "set", remaining_iface, "nomaster"])
                                                    logger.debug("[VXLAN CLEANUP] Removed remaining interface %s from bridge", remaining_iface)
                                                except Exception:
                                                    pass
                        except Exception:
                            pass
                        
                        # Then delete the bridge
                        try:
                            _container_ip(frr_manager, container_name, ["ip", "link", "del", bridge_name])
                            logger.info("[VXLAN CLEANUP] ✅ Successfully removed bridge %s from container %s", bridge_name, container_name)
                            
                            # Verify bridge was removed
                            import time
                            time.sleep(0.5)  # Brief wait for kernel to process
                            if not _container_ip_exists(frr_manager, container_name, bridge_name):
                                logger.info("[VXLAN CLEANUP] ✅ Verified bridge %s was removed", bridge_name)
                            else:
                                logger.warning("[VXLAN CLEANUP] ⚠️ Bridge %s still exists after deletion attempt", bridge_name)
                        except Exception as del_exc:
                            error_msg = str(del_exc).lower()
                            if "cannot find device" in error_msg or "does not exist" in error_msg:
                                logger.debug("[VXLAN CLEANUP] Bridge %s does not exist (already removed)", bridge_name)
                            elif "operation not supported" in error_msg or "device is busy" in error_msg or "resource busy" in error_msg:
                                logger.warning("[VXLAN CLEANUP] ⚠️ Bridge %s still has interfaces attached or is busy, cannot delete: %s", bridge_name, error_msg)
                                # Try to force remove by removing all interfaces again
                                try:
                                    result = frr_manager.client.containers.get(container_name).exec_run(
                                        ["bridge", "link", "show", "master", bridge_name]
                                    )
                                    if result.exit_code == 0:
                                        output = result.output.decode("utf-8", errors="ignore") if isinstance(result.output, bytes) else str(result.output)
                                        logger.warning("[VXLAN CLEANUP] Remaining interfaces on bridge %s: %s", bridge_name, output[:200])
                                except Exception:
                                    pass
                            else:
                                logger.warning("[VXLAN CLEANUP] ❌ Failed to remove bridge %s: %s", bridge_name, del_exc)
                except Exception as bridge_exc:
                    logger.warning("[VXLAN CLEANUP] ❌ Exception while removing bridge %s: %s", bridge_name, bridge_exc)
            
            # Step 5: Remove bridge SVI configuration from FRR (if it exists)
            # Also remove VLAN subinterface SVI if it exists (for VLAN-aware bridges)
            if bridge_name:
                # Remove VLAN subinterface SVI if VLAN-aware mode was used
                if vlan_id and vlan_id > 0:
                    vlan_svi_name = f"vlan{vlan_id}"
                    # Remove VLAN subinterface SVI configuration from FRR if it exists
                    try:
                        _run_vtysh(frr_manager, container_name, [
                            "configure terminal",
                            f"interface {vlan_svi_name}",
                            "shutdown",
                            "no ip address",
                            "exit",
                            "end"
                        ])
                        logger.info("[VXLAN CLEANUP] Removed VLAN subinterface %s SVI configuration from FRR", vlan_svi_name)
                    except Exception as vlan_svi_remove_exc:
                        # VLAN subinterface SVI might not exist in FRR
                        error_msg = str(vlan_svi_remove_exc).lower()
                        if "not found" in error_msg or "does not exist" in error_msg or "no such" in error_msg:
                            logger.debug("[VXLAN CLEANUP] VLAN subinterface %s SVI configuration does not exist in FRR", vlan_svi_name)
                        else:
                            logger.debug("[VXLAN CLEANUP] Failed to remove VLAN subinterface %s SVI from FRR (non-critical): %s", vlan_svi_name, vlan_svi_remove_exc)
                    
                    # Remove VLAN subinterface at kernel level
                    try:
                        _container_ip(frr_manager, container_name, ["ip", "link", "del", vlan_svi_name])
                        logger.info("[VXLAN CLEANUP] Removed VLAN subinterface %s", vlan_svi_name)
                    except Exception as vlan_svi_del_exc:
                        # VLAN subinterface might not exist
                        if "Cannot find device" not in str(vlan_svi_del_exc) and "does not exist" not in str(vlan_svi_del_exc):
                            logger.debug("[VXLAN CLEANUP] Failed to remove VLAN subinterface %s (non-critical): %s", vlan_svi_name, vlan_svi_del_exc)
                
                # Remove bridge SVI configuration from FRR (if it exists)
                try:
                    _run_vtysh(frr_manager, container_name, [
                        "configure terminal",
                        f"interface {bridge_name}",
                        "shutdown",
                        "no ip address",
                        "exit",
                        "end"
                    ])
                    logger.info("[VXLAN CLEANUP] Removed bridge %s SVI configuration from FRR", bridge_name)
                except Exception as svi_remove_exc:
                    # SVI might not exist or interface might not be configured, which is fine
                    error_msg = str(svi_remove_exc).lower()
                    if "not found" in error_msg or "does not exist" in error_msg or "no such" in error_msg:
                        logger.debug("[VXLAN CLEANUP] Bridge %s SVI configuration does not exist in FRR", bridge_name)
                    else:
                        logger.debug("[VXLAN CLEANUP] Failed to remove bridge %s SVI from FRR (non-critical): %s", bridge_name, svi_remove_exc)
            
            return True
        except Exception as exc:
            logger.warning("[VXLAN CLEANUP] Failed to tear down VXLAN in container %s: %s", container_name, exc)
            return False

    # Host-level cleanup (fallback when container doesn't exist or container deletion failed)
    # Try to delete from host even if container deletion was attempted
    host_cleanup_success = False
    
    # First, try with the provided interface name
    if iface:
        try:
            if _interface_exists(iface):
                _run(["ip", "link", "set", iface, "down"])
                _run(["ip", "link", "del", iface])
                logger.info("[VXLAN CLEANUP] Removed host VXLAN interface %s", iface)
                host_cleanup_success = True
            else:
                logger.debug("[VXLAN CLEANUP] Interface %s does not exist on host", iface)
        except subprocess.CalledProcessError as exc:
            logger.debug("[VXLAN CLEANUP] Failed to remove host interface %s: %s", iface, exc.stderr if exc.stderr else exc)
        except Exception as exc:
            logger.debug("[VXLAN CLEANUP] Error removing host interface %s: %s", iface, exc)
    
    # Also try to find and delete interfaces by VNI pattern (in case interface name doesn't match)
    if vni:
        try:
            # Try to find VXLAN interfaces matching the pattern vx{vni}-*
            import subprocess
            result = subprocess.run(
                ["ip", "link", "show", "type", "vxlan"],
                capture_output=True,
                text=True,
                check=False
            )
            if result.returncode == 0:
                import re
                # Look for interfaces matching vx{vni}- pattern
                pattern = rf"vx{vni}-[a-f0-9]{{6}}"
                for line in result.stdout.split('\n'):
                    match = re.search(rf":\s+({pattern}):", line)
                    if match:
                        found_iface = match.group(1)
                        if found_iface != iface:  # Don't try to delete the same interface twice
                            try:
                                subprocess.run(["ip", "link", "set", found_iface, "down"], capture_output=True, check=False)
                                subprocess.run(["ip", "link", "del", found_iface], capture_output=True, check=False)
                                logger.info("[VXLAN CLEANUP] Removed host VXLAN interface %s (found by VNI pattern)", found_iface)
                                host_cleanup_success = True
                            except Exception as pattern_exc:
                                logger.debug("[VXLAN CLEANUP] Failed to remove interface %s found by pattern: %s", found_iface, pattern_exc)
        except Exception as pattern_search_exc:
            logger.debug("[VXLAN CLEANUP] Failed to search for VXLAN interfaces by pattern: %s", pattern_search_exc)
    
    # Also try to remove bridge if it exists
    if bridge_name:
        try:
            if _interface_exists(bridge_name):
                _run(["ip", "link", "set", bridge_name, "down"])
                _run(["ip", "link", "del", bridge_name])
                logger.info("[VXLAN CLEANUP] Removed host bridge %s", bridge_name)
                host_cleanup_success = True
        except Exception as bridge_exc:
            logger.debug("[VXLAN CLEANUP] Failed to remove host bridge %s: %s", bridge_name, bridge_exc)

    # v0.5.263 (audit VXLAN-11): also delete the veth{vni} pair
    # that primary VXLAN setup created (utils/vxlan.py around
    # line 1043). Because the FRR container runs `--net=host`,
    # those veths live in the root namespace and outlive
    # container deletion. Pre-fix, every apply→teardown→re-apply
    # cycle leaked one veth{vni} pair — the `ip link` name
    # space eventually exhausted AND the veth's IP address
    # (see VXLAN-4) stayed reserved so re-apply's `ip addr add`
    # failed with "File exists" (silently swallowed).
    if vni and f"veth{vni}" not in kept:
        for _veth in (f"veth{vni}", f"veth{vni}-peer"):
            try:
                if _interface_exists(_veth):
                    _run(["ip", "link", "set", _veth, "down"])
                    _run(["ip", "link", "del", _veth])
                    logger.info("[VXLAN CLEANUP] Removed host veth %s", _veth)
                    host_cleanup_success = True
            except Exception as veth_exc:
                logger.debug("[VXLAN CLEANUP] Failed to remove host veth %s: %s", _veth, veth_exc)

    return host_cleanup_success


def _device_vrf_args(container_name: str) -> list:
    """Return ['vrf', '<name>'] if the device behind this container has
    been provisioned with a Linux VRF, else [].

    Used to scope `ip route show / replace / del` calls inside the FRR
    container — the container runs --net=host, so these touch the
    host's routing tables, and host routes for VRF-owned ifaces live
    in the VRF's table, not main. Without this, the VXLAN underlay
    route resolution would miss multi-device deployments entirely.

    Recognises both managed container prefixes: `ostg-frr-` (the
    default per-device container) and `dhcp-frr-` (DHCP-client-mode
    devices, see FRRDockerManager._get_container_name). Without
    handling the dhcp-frr- prefix, DHCP-client devices with VXLAN
    silently fell back to the main routing table.
    """
    try:
        from utils.frr_docker import _MANAGED_CONTAINER_PREFIXES, FRRDockerManager
        device_id = None
        for pfx in _MANAGED_CONTAINER_PREFIXES:
            if container_name.startswith(pfx):
                device_id = container_name[len(pfx):]
                break
        if not device_id:
            return []
        mgr = FRRDockerManager()
        vrf_name = mgr.vrf_name_for_device(device_id)
        if not vrf_name:
            return []
        check = subprocess.run(
            ["ip", "-o", "link", "show", vrf_name],
            capture_output=True, text=True, timeout=2,
        )
        if check.returncode == 0 and (check.stdout or "").strip():
            return ["vrf", vrf_name]
    except Exception:
        pass
    return []


def _ensure_vxlan_in_container_iproute(
    *,
    container_name: str,
    frr_manager: Any,
    iface: str,
    vni: int,
    local_ip: str,
    remote_ip: str,
    underlay: str,
    udp_port: int,
    vxlan_config: Optional[Dict[str, Any]] = None,
) -> None:
    # Clean up old bridge and veth interfaces before creating new ones
    # This ensures a clean state when re-applying device configuration
    bridge_name = f"br{vni}"
    veth_name = f"veth{vni}"
    veth_peer = f"{veth_name}-peer"
    
    try:
        # Clean up old veth interfaces
        try:
            _container_ip(frr_manager, container_name, ["ip", "link", "set", veth_name, "down"])
        except Exception:
            pass  # Interface might not exist
        try:
            _container_ip(frr_manager, container_name, ["ip", "link", "del", veth_name])
            logger.debug("[VXLAN] Cleaned up old veth interface %s", veth_name)
        except Exception:
            pass  # Interface might not exist or already deleted
        
        # Clean up old bridge (but keep it if it exists and is configured correctly)
        # We'll check if bridge exists and has correct configuration before deleting
        try:
            bridge_exists = _container_ip_exists(frr_manager, container_name, bridge_name)
            if bridge_exists:
                # Check if bridge has the VXLAN interface attached - if not, it might be orphaned
                try:
                    container = frr_manager.client.containers.get(container_name)
                    bridge_show = container.exec_run(["ip", "link", "show", "master", bridge_name])
                    bridge_output = bridge_show.output.decode("utf-8", errors="ignore") if isinstance(bridge_show.output, bytes) else str(bridge_show.output)
                    # If bridge exists but VXLAN interface is not attached, we might need to clean it up
                    # However, we'll be conservative and only clean up if explicitly needed
                    logger.debug("[VXLAN] Bridge %s exists, will verify configuration", bridge_name)
                except Exception:
                    pass
        except Exception:
            pass
    except Exception as cleanup_exc:
        logger.debug("[VXLAN] Cleanup of old interfaces failed (non-critical): %s", cleanup_exc)
    
    # Check existence and configuration
    exists = _container_ip_exists(frr_manager, container_name, iface)
    needs_recreation = False
    
    if exists:
        # Check if the interface has a multicast group (required for Type-3 routes)
        # If it only has 'remote', we need to recreate it with 'group'
        try:
            container = frr_manager.client.containers.get(container_name)
            check_result = container.exec_run(["ip", "-d", "link", "show", iface])
            check_output = check_result.output.decode("utf-8", errors="ignore") if isinstance(check_result.output, bytes) else str(check_result.output)
            
            # Find the VXLAN configuration line (contains "vxlan id")
            vxlan_line = None
            for line in check_output.split('\n'):
                if 'vxlan id' in line.lower():
                    vxlan_line = line.lower()
                    break
            
            # Check if VXLAN line has 'group' (multicast) or only 'remote' (point-to-point)
            # Also check for 'nolearning' flag which prevents MAC learning (required for L2 VNI)
            # Note: We check the VXLAN line specifically, not the entire output, because
            # "group" appears elsewhere (e.g., "group default" in interface flags)
            if vxlan_line:
                vxlan_tokens = vxlan_line.split()
                has_group_in_vxlan = ' group ' in vxlan_line or 'group' in vxlan_tokens  # Check for "group" as a VXLAN parameter
                has_remote_in_vxlan = ' remote ' in vxlan_line or 'remote' in vxlan_tokens  # Check for "remote" as a VXLAN parameter
                has_nolearning = ' nolearning ' in vxlan_line or 'nolearning' in vxlan_tokens  # Check for "nolearning" flag
                has_remote_only = has_remote_in_vxlan and not has_group_in_vxlan
                
                if has_remote_only:
                    logger.info("[VXLAN] Interface %s exists but only has 'remote', needs recreation with multicast group for Type-3 routes", iface)
                    needs_recreation = True
                elif has_nolearning:
                    logger.info("[VXLAN] Interface %s exists with 'nolearning' flag, needs recreation with MAC learning enabled for L2 VNI", iface)
                    needs_recreation = True
                elif has_group_in_vxlan:
                    logger.debug("[VXLAN] Interface %s already has multicast group configured", iface)
            else:
                # Couldn't find VXLAN line, assume it needs recreation to be safe
                logger.warning("[VXLAN] Could not find VXLAN configuration line for interface %s, assuming recreation needed", iface)
                needs_recreation = True
        except Exception as check_exc:
            logger.warning("[VXLAN] Failed to check interface configuration: %s", check_exc)
            # If we can't check, assume it needs recreation to be safe
            needs_recreation = True
    
    if not exists or needs_recreation:
        if needs_recreation:
            # Delete existing interface to recreate with multicast group
            try:
                logger.info("[VXLAN] Deleting existing interface %s to recreate with multicast group", iface)
                _container_ip(frr_manager, container_name, ["ip", "link", "del", iface])
            except Exception as del_exc:
                logger.warning("[VXLAN] Failed to delete existing interface %s: %s", iface, del_exc)
                # Continue anyway - the create might fail and we'll handle it
        cfg_remote_peers = []
        cfg_multicast_group = None
        if vxlan_config:
            cfg_remote_peers = vxlan_config.get("remote_peers") or []
            cfg_multicast_group = vxlan_config.get("multicast_group") or vxlan_config.get("vxlan_multicast_group")
        # Default behavior: use unicast VXLAN when remote peers are provided (ingress replication).
        # Only fall back to multicast when explicitly requested or when no peers exist (legacy behavior).
        # v0.5.259 (audit VXLAN-7): pre-fix used `239.0.0.{vni % 255}`
        # (a) `%255` (not %256) mapped VNI 0/255/510 → `239.0.0.0`,
        # the network address — unusable as a multicast group; and
        # (b) cross-VNI collisions every 255 VNIs floods BUM
        # traffic between unrelated tenants (peers filter by VNI
        # but the CPU cost is real). Use the full 24-bit VNI across
        # the /8 slot and avoid `.0` / `.255`.
        def _vxlan_default_mcast_group(_v: int) -> str:
            low = _v & 0xff
            if low == 0:
                low = 1
            elif low == 255:
                low = 254
            return f"239.{(_v >> 16) & 0xff}.{(_v >> 8) & 0xff}.{low}"

        use_multicast = bool(cfg_multicast_group)
        if not cfg_remote_peers and not use_multicast:
            cfg_multicast_group = _vxlan_default_mcast_group(vni)
            use_multicast = True

        if use_multicast:
            multicast_group = cfg_multicast_group or _vxlan_default_mcast_group(vni)
            base_cmd = [
                "ip", "link", "add", iface, "type", "vxlan",
                "id", str(vni),
                "local", local_ip,
                "group", multicast_group,
                "dev", underlay,
                "dstport", str(udp_port),
            ]
            logger.debug("[VXLAN] Creating %s with multicast group %s (VNI %s)", iface, multicast_group, vni)
        else:
            base_cmd = [
                "ip",
                "link",
                "add",
                iface,
                "type",
                "vxlan",
                "id",
                str(vni),
                "local",
                local_ip,
                "remote",
                remote_ip,
                "dev",
                underlay,
                "dstport",
                str(udp_port),
            ]
            logger.debug("[VXLAN] Creating %s in unicast mode (remote %s, VNI %s)", iface, remote_ip, vni)
        
        try:
            # CRITICAL: Do NOT use 'nolearning' flag - MAC learning is required
            _container_ip(frr_manager, container_name, base_cmd)
        except Exception as exc:
            msg = str(exc)
            if use_multicast and ("Attribute failed policy validation" in msg or "Operation not supported" in msg):
                # Retry once (some kernels momentarily reject multicast config)
                try:
                    _container_ip(frr_manager, container_name, base_cmd)
                except Exception as exc2:
                    logger.warning("[VXLAN] Multicast group configuration failed, falling back to remote-only: %s", exc2)
                    base_cmd_remote = [
                        "ip",
                        "link",
                        "add",
                        iface,
                        "type",
                        "vxlan",
                        "id",
                        str(vni),
                        "local",
                        local_ip,
                        "remote",
                        remote_ip,
                        "dev",
                        underlay,
                        "dstport",
                        str(udp_port),
                    ]
                    _container_ip(frr_manager, container_name, base_cmd_remote)
                    use_multicast = False
            elif "File exists" in msg or "A VXLAN device with the specified VNI already exists" in msg:
                try:
                    _container_ip(frr_manager, container_name, ["ip", "link", "del", iface])
                except Exception:
                    pass
                try:
                    _container_ip(frr_manager, container_name, base_cmd)
                except Exception as exc2:
                    if use_multicast:
                        logger.warning("[VXLAN] Multicast group configuration failed after recreate, falling back to remote-only: %s", exc2)
                        base_cmd_remote = [
                            "ip",
                            "link",
                            "add",
                            iface,
                            "type",
                            "vxlan",
                            "id",
                            str(vni),
                            "local",
                            local_ip,
                            "remote",
                            remote_ip,
                            "dev",
                            underlay,
                            "dstport",
                            str(udp_port),
                        ]
                        _container_ip(frr_manager, container_name, base_cmd_remote)
                        use_multicast = False
                    else:
                        raise
            else:
                raise
    # Bring up
    _container_ip(frr_manager, container_name, ["ip", "link", "set", iface, "up"])

    # v0.5.263 (audit VXLAN-6): head-end / ingress-replication BUM
    # (RFC 7348 §4.2) needs one FDB entry per remote VTEP:
    #   bridge fdb append 00:00:00:00:00:00 dev <vxlan> dst <peer>
    # Pre-fix only remote_peers[0] was programmed as the VXLAN
    # link's `remote` attribute — every other peer was silently
    # dropped. In a 3+ VTEP fabric BUM traffic reached only the
    # first peer; MAC learning + Type-2 route generation on the
    # rest was blackhole.
    _all_peers = list((vxlan_config or {}).get("remote_peers") or [])
    _extra_peers = [p for p in _all_peers if p and p != remote_ip]
    if _extra_peers and not use_multicast:
        for _peer in _extra_peers:
            try:
                _container_ip(frr_manager, container_name, [
                    "bridge", "fdb", "append",
                    "00:00:00:00:00:00",
                    "dev", iface,
                    "dst", str(_peer),
                ])
                logger.info(
                    "[VXLAN] head-end FDB entry: %s → %s (VNI %s)",
                    iface, _peer, vni,
                )
            except Exception as _fdb_exc:
                if "File exists" not in str(_fdb_exc):
                    logger.warning(
                        "[VXLAN] failed to add FDB entry for peer %s "
                        "on %s (VNI %s): %s",
                        _peer, iface, vni, _fdb_exc,
                    )

    # Get VLAN ID from config if provided (for VLAN-aware mode)
    vlan_id = None
    if vxlan_config:
        vlan_id = vxlan_config.get("vlan_id")
        try:
            vlan_id = int(vlan_id) if vlan_id is not None and str(vlan_id).strip() else None
        except (TypeError, ValueError):
            vlan_id = None
    
    # Configure VXLAN interface in FRR so zebra knows about it
    # This is required for advertise-all-vni to work in BGP EVPN
    # FRR 10.0 doesn't support 'vxlan id' under interface, but we can still configure the interface
    # so zebra tracks it, which allows EVPN to advertise the VNI
    # For EVPN to generate routes with advertise-svi-ip, we need to associate the VXLAN interface
    # with a bridge and configure the bridge with the VNI
    try:
        # Configure the VXLAN interface in FRR
        _run_vtysh(frr_manager, container_name, [
            "configure terminal",
            f"interface {iface}",
            "no shutdown",
            "exit",
        ])
        
        # Create a bridge for this VNI if it doesn't exist
        # Bridge name format: br{vni} (e.g., br5000)
        bridge_name = f"br{vni}"
        
        # Get VLAN ID for VLAN-aware mode (if configured)
        # vlan_id is already extracted above from vxlan_config
        
        # Check if bridge exists, if not create it
        # Note: Bridge creation via ip link is done at kernel level, not via FRR
        # FRR will automatically recognize bridges created via ip link
        try:
            # Clean up old bridge if it exists (bring down and delete)
            # This ensures a clean state when re-applying device configuration
            bridge_exists = _container_ip_exists(frr_manager, container_name, bridge_name)
            if bridge_exists:
                try:
                    # Remove all interfaces from bridge first
                    try:
                        container = frr_manager.client.containers.get(container_name)
                        bridge_links = container.exec_run(["ip", "link", "show", "master", bridge_name])
                        bridge_output = bridge_links.output.decode("utf-8", errors="ignore") if isinstance(bridge_links.output, bytes) else str(bridge_links.output)
                        # Parse and remove interfaces from bridge
                        for line in bridge_output.split('\n'):
                            if ':' in line and 'state' in line:
                                # Extract interface name (format: "NNN: ifname@...")
                                parts = line.split(':')
                                if len(parts) >= 2:
                                    iface_name = parts[1].split('@')[0].strip()
                                    if iface_name and iface_name != bridge_name:
                                        try:
                                            _container_ip(frr_manager, container_name, ["ip", "link", "set", iface_name, "nomaster"])
                                            logger.debug("[VXLAN] Removed interface %s from old bridge %s", iface_name, bridge_name)
                                        except Exception:
                                            pass
                    except Exception:
                        pass
                    
                    # Bring down and delete old bridge
                    try:
                        _container_ip(frr_manager, container_name, ["ip", "link", "set", bridge_name, "down"])
                    except Exception:
                        pass
                    try:
                        _container_ip(frr_manager, container_name, ["ip", "link", "del", bridge_name])
                        logger.debug("[VXLAN] Cleaned up old bridge %s", bridge_name)
                    except Exception:
                        pass
                except Exception as cleanup_exc:
                    logger.debug("[VXLAN] Failed to clean up old bridge (non-critical): %s", cleanup_exc)
            
            # Try to create bridge via ip link (if it doesn't exist)
            # Create plain bridge (no VLAN filtering) by default for better compatibility
            # "File exists" errors are expected and can be ignored
            try:
                _container_ip(frr_manager, container_name, ["ip", "link", "add", "name", bridge_name, "type", "bridge"])
                logger.info("[VXLAN] ✅ Created new plain bridge %s (no VLAN filtering)", bridge_name)
            except Exception as create_exc:
                create_exc_str = str(create_exc)
                if "File exists" not in create_exc_str and "already exists" not in create_exc_str.lower():
                    logger.error("[VXLAN] ❌ Failed to create bridge %s: %s", bridge_name, create_exc_str)
                    raise
                logger.debug("[VXLAN] Bridge %s already exists", bridge_name)
            
            # CRITICAL: Bring up the bridge immediately after creation
            # This ensures the bridge is in a usable state
            try:
                _container_ip(frr_manager, container_name, ["ip", "link", "set", bridge_name, "up"])
                logger.debug("[VXLAN] Brought up bridge %s", bridge_name)
            except Exception as up_exc:
                logger.warning("[VXLAN] Failed to bring up bridge %s (may already be up): %s", bridge_name, str(up_exc))
            
            # Configure VLAN-aware mode ONLY if VLAN ID is explicitly specified and > 0
            # Default: Plain bridge without VLAN filtering (better for simple VXLAN setups)
            # CRITICAL: VLAN filtering must be enabled BEFORE adding VLANs to interfaces
            if vlan_id and vlan_id > 0:
                try:
                    # Enable VLAN filtering (VLAN-aware mode) - MUST be done before adding VLANs
                    # This must be done while bridge is down or just created
                    _container_ip(frr_manager, container_name, ["ip", "link", "set", bridge_name, "type", "bridge", "vlan_filtering", "1"])
                    logger.info("[VXLAN] Enabled VLAN-aware mode on bridge %s (VLAN %s → VNI %s)", bridge_name, vlan_id, vni)
                    
                    # Remove default VLAN 1 from bridge (if it exists) before adding the specified VLAN
                    try:
                        _container_ip(frr_manager, container_name, ["bridge", "vlan", "del", "vid", "1", "dev", bridge_name, "self"])
                        logger.debug("[VXLAN] Removed default VLAN 1 from bridge %s", bridge_name)
                    except Exception:
                        # VLAN 1 might not exist, which is fine
                        pass
                    
                    # Add specified VLAN to bridge
                    _container_ip(
                        frr_manager,
                        container_name,
                        [
                            "bridge",
                            "vlan",
                            "add",
                            "vid",
                            str(vlan_id),
                            "dev",
                            bridge_name,
                            "self",
                            "pvid",
                            "untagged",
                        ],
                    )
                    logger.info("[VXLAN] Added VLAN %s to bridge %s (self pvid)", vlan_id, bridge_name)
                except Exception as vlan_exc:
                    logger.warning("[VXLAN] Failed to configure VLAN-aware mode on bridge %s: %s", bridge_name, vlan_exc)
            
            # Set bridge MAC address (consistent MAC for stability)
            # v0.5.259 (audit VXLAN-1): encode all 24 bits of the VNI
            # into the MAC. Pre-fix `aa:bb:cc:00:{(vni>>8)&0xff}:{vni&0xff}`
            # dropped the top byte, so VNI 5000 (0x001388) and VNI
            # 70536 (0x011388) both produced `aa:bb:cc:00:13:88` —
            # two bridges with the same MAC on the same host cause
            # STP + remote-VTEP learning chaos. Now: aa:bb:{high}:{mid}
            # :{low}:01 uses the full 24-bit space.
            try:
                bridge_mac = f"aa:bb:{(vni >> 16) & 0xff:02x}:{(vni >> 8) & 0xff:02x}:{vni & 0xff:02x}:01"
                _container_ip(frr_manager, container_name, ["ip", "link", "set", bridge_name, "addr", bridge_mac])
                logger.debug("[VXLAN] Set bridge MAC address %s for %s", bridge_mac, bridge_name)
            except Exception as mac_exc:
                logger.debug("[VXLAN] Could not set bridge MAC address (non-critical): %s", mac_exc)
            
            # Bring bridge up (before configuring VLANs if VLAN-aware mode)
            try:
                _container_ip(frr_manager, container_name, ["ip", "link", "set", bridge_name, "up"])
                logger.debug("[VXLAN] Brought bridge %s up", bridge_name)
            except Exception as up_exc:
                logger.debug("[VXLAN] Bridge %s may already be up: %s", bridge_name, up_exc)
            
            # Re-apply VLAN filtering after bridge is up (only if VLAN-aware mode)
            # For plain bridge mode (no VLAN), skip this step
            if vlan_id and vlan_id > 0:
                try:
                    _container_ip(frr_manager, container_name, ["ip", "link", "set", bridge_name, "type", "bridge", "vlan_filtering", "1"])
                    logger.debug("[VXLAN] Re-enabled VLAN filtering on bridge %s after bringing it up", bridge_name)
                except Exception as vlan_filter_exc:
                    logger.debug("[VXLAN] Could not re-enable VLAN filtering (non-critical): %s", vlan_filter_exc)
            else:
                logger.debug("[VXLAN] Using plain bridge mode (no VLAN filtering) for %s", bridge_name)
            
            logger.debug("[VXLAN] Created/verified bridge %s for VNI %s", bridge_name, vni)
        except Exception as bridge_exc:
            logger.warning("[VXLAN] Failed to create bridge %s: %s", bridge_name, bridge_exc)
        
        # Optionally create a veth pair attached to bridge to trigger MAC learning and route generation
        # This helps ensure Type-2 routes are generated and can be useful for testing
        try:
            veth_name = f"veth{vni}"
            veth_peer = f"{veth_name}-peer"
            # Try to create veth pair (ignore if it already exists)
            try:
                _container_ip(frr_manager, container_name, ["ip", "link", "add", veth_name, "type", "veth", "peer", "name", veth_peer])
                logger.debug("[VXLAN] Created veth pair %s/%s for VNI %s", veth_name, veth_peer, vni)
            except Exception as veth_create_exc:
                if "File exists" not in str(veth_create_exc):
                    logger.debug("[VXLAN] Could not create veth pair (non-critical): %s", veth_create_exc)
            
            # Attach veth to bridge and bring it up
            try:
                _container_ip(frr_manager, container_name, ["ip", "link", "set", veth_name, "master", bridge_name])
                _container_ip(frr_manager, container_name, ["ip", "link", "set", veth_name, "up"])
                _container_ip(frr_manager, container_name, ["ip", "link", "set", veth_peer, "up"])
                
                # Add IP address to veth interface to trigger MAC learning and route generation.
                # v0.5.263 (audit VXLAN-4): derive the last-octet
                # from a stable hash of device_id so multiple
                # devices with loopbacks in the same /24 (common in
                # fabric loopback pools like 192.255.0.0/24) don't
                # all collide on `<net>.10/24`. Pre-fix, only the
                # first device's veth got the IP; every subsequent
                # `ip addr add` failed with "File exists" (silently
                # swallowed) → subsequent devices' L2 VNIs had no
                # ARP entries → no Type-2 routes generated. Use a
                # deterministic per-device suffix in [11, 250] to
                # stay well clear of common .1 (gateway) and .10
                # (legacy behavior for backward-compat when only one
                # device is in the subnet).
                # v0.5.363 (audit vxlan-veth-ip-assumes-v4, A6): pre-fix,
                # `veth_ip = f"{local_ip.rsplit('.', 1)[0]}.{_suffix}/24"`
                # built the veth IP by string-slicing the last octet.
                # For an IPv6 VTEP (`local_ip=2001:db8::10`) this
                # produces nonsense (`2001:db8:.11/24`), `ip addr add`
                # rejects it, the except-swallow hides the failure, and
                # the L2 VNI has no ARP anchor → Type-2 EVPN routes
                # never generate. Now: detect family and build a
                # family-appropriate host address, or skip the veth-IP
                # step entirely for v6 (netgen's v6 EVPN path doesn't
                # need the same anchor shape — see v0.5.263 IPv6 EVPN
                # for that plumbing).
                try:
                    import hashlib as _hashlib
                    import ipaddress as _ipa
                    _digest = int(_hashlib.md5(str(device_id).encode()).hexdigest()[:8], 16)
                    _suffix = 11 + (_digest % 240)  # [11, 250]
                    try:
                        _local_addr = _ipa.ip_address(str(local_ip).split("/")[0])
                    except (ValueError, _ipa.AddressValueError):
                        _local_addr = None
                    if _local_addr is not None and _local_addr.version == 4:
                        veth_ip = f"{local_ip.rsplit('.', 1)[0]}.{_suffix}/24"
                        _container_ip(frr_manager, container_name, ["ip", "addr", "add", veth_ip, "dev", veth_name])
                        logger.debug("[VXLAN] Added IPv4 address %s to veth interface %s (device=%s)", veth_ip, veth_name, device_id)
                    elif _local_addr is not None and _local_addr.version == 6:
                        # v6 VTEP: skip the v4 anchor step. v0.5.263's
                        # IPv6 EVPN plumbing installs ND anchors via a
                        # different code path.
                        logger.debug(
                            "[VXLAN] v0.5.363: local_ip %s is IPv6 — "
                            "skipping v4-shaped veth anchor (would build "
                            "malformed address). v6 ND anchors go via the "
                            "v0.5.263 EVPN path.",
                            local_ip,
                        )
                    else:
                        logger.debug(
                            "[VXLAN] v0.5.363: local_ip %r could not be "
                            "parsed as v4 or v6; skipping veth anchor.",
                            local_ip,
                        )
                except Exception as veth_ip_exc:
                    if "File exists" not in str(veth_ip_exc):
                        logger.debug("[VXLAN] Could not add IP address to veth interface (non-critical): %s", veth_ip_exc)
                
                # Configure VLAN on veth interface if VLAN-aware mode is enabled
                if vlan_id and vlan_id > 0:
                    try:
                        # Remove VLAN 1 from veth, then add VLAN 100 as PVID
                        try:
                            _container_ip(frr_manager, container_name, ["bridge", "vlan", "del", "vid", "1", "dev", veth_name, "pvid"])
                        except Exception:
                            pass
                        _container_ip(frr_manager, container_name, ["bridge", "vlan", "add", "vid", str(vlan_id), "dev", veth_name, "pvid", "untagged"])
                        logger.info("[VXLAN] Added VLAN %s as PVID to veth interface %s", vlan_id, veth_name)
                    except Exception as veth_vlan_exc:
                        logger.debug("[VXLAN] Could not configure VLAN on veth interface: %s", veth_vlan_exc)
                
                logger.debug("[VXLAN] Attached veth pair %s/%s to bridge %s", veth_name, veth_peer, bridge_name)
            except Exception as veth_attach_exc:
                logger.debug("[VXLAN] Could not attach veth pair to bridge (non-critical): %s", veth_attach_exc)
        except Exception as veth_exc:
            logger.debug("[VXLAN] Veth pair creation failed (non-critical): %s", veth_exc)
        
        # Add VXLAN interface to bridge via ip link
        try:
            _container_ip(frr_manager, container_name, ["ip", "link", "set", iface, "master", bridge_name])
            logger.info("[VXLAN] Added VXLAN interface %s to bridge %s", iface, bridge_name)
            
            # Ensure VXLAN interface is up after adding to bridge (may have been brought down)
            try:
                _container_ip(frr_manager, container_name, ["ip", "link", "set", iface, "up"])
                logger.debug("[VXLAN] Brought up VXLAN interface %s after adding to bridge", iface)
            except Exception as up_iface_exc:
                logger.debug("[VXLAN] VXLAN interface %s may already be up: %s", iface, up_iface_exc)
            
            # If VLAN-aware mode, add VLAN to VXLAN interface with PVID
            # This ensures the VXLAN interface uses the correct VLAN as PVID
            if vlan_id and vlan_id > 0:
                try:
                    # Remove default VLAN 1 PVID first, then add VLAN 100 as PVID
                    _container_ip(frr_manager, container_name, ["bridge", "vlan", "del", "vid", "1", "dev", iface, "pvid"])
                    _container_ip(frr_manager, container_name, ["bridge", "vlan", "add", "vid", str(vlan_id), "dev", iface, "pvid", "untagged"])
                    logger.info("[VXLAN] Added VLAN %s as PVID to VXLAN interface %s", vlan_id, iface)
                except Exception as vlan_iface_exc:
                    logger.warning("[VXLAN] Failed to add VLAN %s to VXLAN interface %s: %s", vlan_id, iface, vlan_iface_exc)
        except Exception as bridge_add_exc:
            # Interface might already be in bridge, which is fine
            if "File exists" not in str(bridge_add_exc) and "already" not in str(bridge_add_exc).lower():
                logger.warning("[VXLAN] Failed to add VXLAN interface %s to bridge %s: %s", iface, bridge_name, bridge_add_exc)
            else:
                logger.debug("[VXLAN] VXLAN interface %s may already be in bridge %s", iface, bridge_name)
        
        # Configure bridge in FRR with SVI (Switched Virtual Interface) IP address
        # This is CRITICAL for FRR to recognize the VNI as L2 and generate Type-2 EVPN routes
        # An SVI (IP address on the bridge) is required for L2 VNI detection
        # IMPORTANT: Bridge SVI should use a DIFFERENT subnet from loopback/VTEP IPs
        # This prevents routing conflicts and allows proper separation of overlay/underlay
        try:
            import ipaddress
            
            # Check if bridge SVI IP/subnet is explicitly configured
            bridge_svi_ip = vxlan_config.get("bridge_svi_ip") if vxlan_config else None
            bridge_svi_subnet = vxlan_config.get("bridge_svi_subnet") if vxlan_config else None
            
            if bridge_svi_ip:
                # Use explicitly configured bridge SVI IP
                # Check if IP already contains prefix (e.g., "20.0.0.100/24")
                if '/' in str(bridge_svi_ip):
                    # IP already has prefix, use it as-is
                    svi_ip_str = str(bridge_svi_ip)
                    logger.info("[VXLAN] Using explicitly configured bridge SVI IP (with prefix): %s", svi_ip_str)
                elif bridge_svi_subnet:
                    # Validate subnet format (e.g., "24" or "192.168.100.0/24")
                    try:
                        if '/' in bridge_svi_subnet:
                            svi_ip_str = f"{bridge_svi_ip}/{bridge_svi_subnet.split('/')[-1]}"
                        else:
                            # Assume it's a prefix length
                            svi_ip_str = f"{bridge_svi_ip}/{bridge_svi_subnet}"
                    except Exception:
                        svi_ip_str = f"{bridge_svi_ip}/24"
                    logger.info("[VXLAN] Using explicitly configured bridge SVI IP: %s", svi_ip_str)
                else:
                    # Use /24 as default if subnet not specified
                    svi_ip_str = f"{bridge_svi_ip}/24"
                    logger.info("[VXLAN] Using explicitly configured bridge SVI IP: %s", svi_ip_str)
            elif bridge_svi_subnet:
                # Only subnet provided, derive IP from subnet
                try:
                    subnet_network = ipaddress.IPv4Network(bridge_svi_subnet, strict=False)
                    # Use .100 as the host IP in the subnet
                    svi_ip = str(subnet_network.network_address + 100)
                    svi_ip_str = f"{svi_ip}/{subnet_network.prefixlen}"
                    logger.info("[VXLAN] Using bridge SVI subnet %s, derived IP: %s", bridge_svi_subnet, svi_ip_str)
                except Exception:
                    # Fallback to default
                    svi_ip_str = "10.0.0.100/24"
                    logger.warning("[VXLAN] Failed to parse bridge_svi_subnet %s, using default: %s", bridge_svi_subnet, svi_ip_str)
            else:
                # No explicit configuration - use a different subnet from loopback/VTEP
                # Default: Use 10.0.0.0/24 subnet for bridge SVI (different from typical loopback subnets)
                # This ensures bridge SVI is in a separate subnet from VTEP/loopback IPs
                try:
                    local_ip_obj = ipaddress.IPv4Address(local_ip)
                    # Check if local_ip is in common loopback ranges
                    if local_ip_obj in ipaddress.IPv4Network("192.255.0.0/16") or \
                       local_ip_obj in ipaddress.IPv4Network("192.168.0.0/16"):
                        # Use 10.0.0.0/24 for bridge SVI (different subnet)
                        # v0.5.259 (audit VXLAN-3): `100 + (vni % 256)` overflows the 0-255
                        # byte range for vni % 256 >= 156, producing invalid IPs like
                        # `10.0.0.256/24` (VNI 156) or `10.0.19.336/24` (VNI 5100).
                        # `ip addr add` rejected these silently → SVI never came up
                        # → EVPN Type-2 routes never advertised (silent blackhole).
                        # Bijective mapping: full 24-bit VNI spread across the /8.
                        svi_ip_str = f"10.{(vni >> 16) & 0xff}.{(vni >> 8) & 0xff}.{vni & 0xff}/24"
                    else:
                        # For other ranges, use a derived subnet
                        # Use 10.0.0.0/24 as base, vary based on VNI
                        # v0.5.259 (audit VXLAN-3): `100 + (vni % 256)` overflows the 0-255
                        # byte range for vni % 256 >= 156, producing invalid IPs like
                        # `10.0.0.256/24` (VNI 156) or `10.0.19.336/24` (VNI 5100).
                        # `ip addr add` rejected these silently → SVI never came up
                        # → EVPN Type-2 routes never advertised (silent blackhole).
                        # Bijective mapping: full 24-bit VNI spread across the /8.
                        svi_ip_str = f"10.{(vni >> 16) & 0xff}.{(vni >> 8) & 0xff}.{vni & 0xff}/24"
                    logger.info("[VXLAN] Using default bridge SVI subnet (separate from VTEP): %s", svi_ip_str)
                except Exception:
                    # Fallback: use a default subnet different from common loopback ranges.
                    # v0.5.259 (audit VXLAN-3): use the bijective 24-bit
                    # mapping here too so the exception path doesn't
                    # regress to the overflow-prone `100 + (vni%256)`.
                    svi_ip_str = f"10.{(vni >> 16) & 0xff}.{(vni >> 8) & 0xff}.{vni & 0xff}/24"
                    logger.info("[VXLAN] Using fallback bridge SVI IP: %s", svi_ip_str)
            
            # For VLAN-aware bridges, create a VLAN subinterface as the SVI (per FRR EVPN documentation)
            # For plain bridges, use the bridge itself as the SVI
            svi_interface = bridge_name  # Default: use bridge as SVI
            if vlan_id and vlan_id > 0:
                # VLAN-aware mode: Create VLAN subinterface as SVI (per FRR EVPN best practices)
                # According to FRR docs: "In Linux an SVI can either be a traditional bridge or a VLAN subinterface of a VLAN-aware bridge"
                vlan_svi_name = f"vlan{vlan_id}"
                try:
                    # Check if VLAN subinterface already exists
                    try:
                        _container_ip(frr_manager, container_name, ["ip", "link", "show", vlan_svi_name])
                        logger.debug("[VXLAN] VLAN subinterface %s already exists", vlan_svi_name)
                    except Exception:
                        # Create VLAN subinterface linked to bridge
                        _container_ip(frr_manager, container_name, ["ip", "link", "add", vlan_svi_name, "link", bridge_name, "type", "vlan", "id", str(vlan_id)])
                        logger.info("[VXLAN] Created VLAN subinterface %s (VLAN %s) as SVI for bridge %s", vlan_svi_name, vlan_id, bridge_name)
                    
                    # Set unique MAC address for VLAN subinterface (per FRR docs recommendation)
                    try:
                        # Use bridge MAC with VLAN ID in last octet for uniqueness.
                        # v0.5.259 (audit VXLAN-2): pre-fix used
                        # `(vni & 0xff) + (vlan_id & 0xff)` for the last octet,
                        # which overflows to 3+ hex digits for values > 255
                        # (e.g. VNI 5000 low=0x88 + VLAN 200 = 0x150 → invalid
                        # `aa:bb:cc:00:13:150`). `ip link set addr` failed and
                        # the "non-critical" swallow below left the interface
                        # with an arbitrary MAC. XOR keeps the last octet
                        # inside the byte range while still varying with both
                        # VNI and VLAN.
                        vlan_svi_mac = f"aa:bb:cc:00:{(vni >> 8) & 0xff:02x}:{((vni & 0xff) ^ (vlan_id & 0xff)) & 0xff:02x}"
                        _container_ip(frr_manager, container_name, ["ip", "link", "set", vlan_svi_name, "addr", vlan_svi_mac])
                        logger.debug("[VXLAN] Set VLAN subinterface MAC address %s", vlan_svi_mac)
                    except Exception as mac_exc:
                        logger.debug("[VXLAN] Could not set VLAN subinterface MAC (non-critical): %s", mac_exc)
                    
                    # Bring up VLAN subinterface
                    try:
                        _container_ip(frr_manager, container_name, ["ip", "link", "set", vlan_svi_name, "up"])
                        logger.debug("[VXLAN] Brought up VLAN subinterface %s", vlan_svi_name)
                    except Exception as up_exc:
                        logger.debug("[VXLAN] VLAN subinterface %s may already be up: %s", vlan_svi_name, up_exc)
                    
                    svi_interface = vlan_svi_name
                    logger.info("[VXLAN] Using VLAN subinterface %s as SVI (VLAN-aware bridge mode)", vlan_svi_name)
                except Exception as vlan_svi_exc:
                    logger.warning("[VXLAN] Failed to create VLAN subinterface for SVI, falling back to bridge: %s", vlan_svi_exc)
                    svi_interface = bridge_name
            
            # Flush any existing addresses on SVI interface before adding SVI IP (ensures clean state)
            try:
                _container_ip(frr_manager, container_name, ["ip", "addr", "flush", "dev", svi_interface])
                logger.debug("[VXLAN] Flushed existing addresses on SVI interface %s", svi_interface)
            except Exception as flush_exc:
                logger.debug("[VXLAN] Could not flush addresses on SVI interface (non-critical): %s", flush_exc)
            
            # Add IP address at kernel level first (required for FRR to recognize it)
            try:
                _container_ip(frr_manager, container_name, ["ip", "addr", "add", svi_ip_str, "dev", svi_interface])
                logger.debug("[VXLAN] Added IP address %s to SVI interface %s at kernel level", svi_ip_str, svi_interface)
            except Exception as ip_add_exc:
                if "File exists" not in str(ip_add_exc):
                    logger.warning("[VXLAN] Failed to add IP address to SVI interface %s at kernel level: %s", svi_interface, ip_add_exc)
            
            # Also configure in FRR so zebra knows about it
            # CRITICAL: Configure the bridge interface in FRR so EVPN can recognize it
            try:
                _run_vtysh(frr_manager, container_name, [
                    f"interface {svi_interface}",
                    "no shutdown",
                    f"ip address {svi_ip_str}",
                    "exit",
                    "end"
                ])
                logger.info("[VXLAN] ✅ Configured interface %s in FRR with IP %s", svi_interface, svi_ip_str)
            except Exception as frr_iface_exc:
                logger.error("[VXLAN] ❌ Failed to configure interface %s in FRR: %s", svi_interface, str(frr_iface_exc))
                # Don't raise - kernel-level IP is already set, FRR might pick it up automatically
            
            # Force EVPN daemon to re-evaluate SVI association by toggling advertise-all-vni
            # This is a workaround for FRR issue where EVPN daemon doesn't immediately recognize SVI
            # Try common ASNs (65000 is the default in OSTG)
            try:
                bgp_asns = ["65000", "65001"]  # Try common ASNs
                toggled = False
                for bgp_asn in bgp_asns:
                    try:
                        _run_vtysh(frr_manager, container_name, [
                            "configure terminal",
                            f"router bgp {bgp_asn}",
                            "address-family l2vpn evpn",
                            "no advertise-all-vni",
                            "advertise-all-vni",
                            "exit-address-family",
                            "end"
                        ])
                        logger.debug("[VXLAN] Toggled advertise-all-vni to force EVPN SVI recognition (ASN: %s)", bgp_asn)
                        toggled = True
                        break
                    except Exception:
                        continue  # Try next ASN
                if not toggled:
                    logger.debug("[VXLAN] Could not toggle advertise-all-vni (ASN not found)")
            except Exception as toggle_exc:
                logger.debug("[VXLAN] Failed to toggle advertise-all-vni (non-critical): %s", toggle_exc)
            
            logger.info("[VXLAN] Configured %s as SVI with IP %s for L2 VNI recognition", svi_interface, svi_ip_str)
            logger.info("[VXLAN] VNI %s should now be recognized as L2 by FRR for EVPN route generation", vni)
            if vlan_id and vlan_id > 0:
                logger.info("[VXLAN] Using VLAN subinterface %s as SVI (VLAN-aware bridge mode, per FRR EVPN best practices)", svi_interface)
        except Exception as bridge_config_exc:
            logger.warning("[VXLAN] Failed to configure bridge %s SVI in FRR (non-critical): %s", bridge_name, bridge_config_exc)
        
        # Configure VLAN-to-VNI mapping in FRR if VLAN-aware mode
        # NOTE: FRR 10.5.0 auto-detects VLAN-to-VNI mapping from bridge VLAN configuration
        # The explicit `vxlan vlan` command may not be available in all FRR versions
        # FRR detects the mapping when:
        # 1. Bridge has VLAN filtering enabled
        # 2. VXLAN interface is a member of the bridge with VLAN as PVID
        # 3. VLAN subinterface exists on the bridge
        if vlan_id and vlan_id > 0:
            # Try explicit configuration (may not be available in FRR 10.5.0)
            mapping_configured = False
            try:
                _run_vtysh(frr_manager, container_name, [
                    "configure terminal",
                    f"vxlan vlan {vlan_id} vni {vni}",
                    "exit",
                    "write"
                ])
                logger.info("[VXLAN] Configured VLAN-aware mapping: VLAN %s → VNI %s in FRR (explicit)", vlan_id, vni)
                mapping_configured = True
            except Exception as vlan_vni_exc:
                # Command may not be available in FRR 10.5.0 - FRR auto-detects from bridge config
                logger.debug("[VXLAN] Explicit VLAN-to-VNI mapping command not available (FRR will auto-detect): %s", vlan_vni_exc)
            
            # Verify the mapping is detected by FRR (auto-detection)
            try:
                import time
                time.sleep(1)  # Give FRR time to detect the mapping
                container = frr_manager.client.containers.get(container_name)
                evpn_vni_result = container.exec_run(["vtysh", "-c", f"show evpn vni {vni} detail"])
                evpn_vni_output = evpn_vni_result.output.decode("utf-8", errors="ignore") if isinstance(evpn_vni_result.output, bytes) else str(evpn_vni_result.output)
                
                # Check if VLAN is detected in EVPN VNI output
                if f"Vlan: {vlan_id}" in evpn_vni_output or f"Vlan: {vlan_id}" in evpn_vni_output:
                    logger.info("[VXLAN] ✅ Verified VLAN-to-VNI mapping: VLAN %s → VNI %s (auto-detected by FRR)", vlan_id, vni)
                else:
                    logger.warning("[VXLAN] ⚠️ VLAN-to-VNI mapping may not be detected. Expected Vlan: %s in EVPN VNI %s", vlan_id, vni)
            except Exception as verify_exc:
                logger.debug("[VXLAN] Could not verify VLAN-to-VNI mapping (non-critical): %s", verify_exc)
    except Exception as exc:
        logger.warning("[VXLAN] Failed to configure VXLAN interface in FRR (non-critical): %s", exc)
    
    # Ensure reachability to remote endpoint: check if route exists via routing protocol (OSPF/BGP/etc)
    # Only add static kernel route if no routing protocol route exists
    # This allows OSPF/BGP to manage the route instead of forcing a static kernel route
    try:
        container = frr_manager.client.containers.get(container_name)
        
        # First, check FRR's routing table via vtysh to see if OSPF/BGP/ISIS has the route
        has_protocol_route = False
        try:
            frr_route_result = container.exec_run(["vtysh", "-c", f"show ip route {remote_ip}"])
            frr_route_output = frr_route_result.output.decode("utf-8", errors="ignore") if isinstance(frr_route_result.output, bytes) else str(frr_route_result.output)
            
            # Check if route exists via a routing protocol (not kernel/connected)
            protocol_keywords = ['ospf', 'bgp', 'isis', 'rip', 'eigrp']
            for keyword in protocol_keywords:
                if f'via "{keyword}"' in frr_route_output.lower() or f'Known via "{keyword}"' in frr_route_output:
                    has_protocol_route = True
                    logger.debug("[VXLAN] Route to remote endpoint %s already exists via %s, skipping static route", remote_ip, keyword.upper())
                    break
        except Exception as frr_check_exc:
            logger.debug("[VXLAN] Could not check FRR routing table for %s: %s", remote_ip, frr_check_exc)
        
        # Scope the kernel-route operations to the device's VRF when
        # one exists. Without this, `ip route show/replace` runs
        # against the main routing table, but the VXLAN underlay
        # iface for a multi-device deployment lives in vrf-<id>, so
        # the route lookup misses entirely and the underlay never
        # resolves the remote VTEP.
        vrf_args = _device_vrf_args(container_name)

        # If protocol route exists, remove any kernel route we might have added previously
        if has_protocol_route:
            try:
                # Try to remove kernel route if it exists
                _container_ip(frr_manager, container_name, ["ip", "route", "del", f"{remote_ip}/32"] + vrf_args)
                logger.debug("[VXLAN] Removed kernel route to %s to allow %s route to be used", remote_ip, "protocol")
            except Exception:
                pass  # Route might not exist, ignore
        else:
            # No protocol route found, check kernel routing table and add static route if needed
            # Check if kernel route already exists (in the device's VRF if applicable).
            route_result = container.exec_run(["ip", "route", "show"] + vrf_args + [remote_ip])
            route_output = route_result.output.decode("utf-8", errors="ignore") if isinstance(route_result.output, bytes) else str(route_result.output)

            route_output = route_output.strip()
            local_prefix = vxlan_config.get("local_prefix_len") if vxlan_config else None
            underlay_gateway = vxlan_config.get("underlay_gateway") if vxlan_config else None
            needs_route = True
            if route_output:
                if underlay_gateway and f"via {underlay_gateway}" in route_output:
                    needs_route = False
                elif (not underlay_gateway) and local_prefix and _remote_in_local_subnet(local_ip, remote_ip, local_prefix):
                    needs_route = False

            # Only add/replace static route if required
            if needs_route:
                route_iface = vxlan_config.get("underlay_route_interface") if vxlan_config else None
                if not route_iface:
                    route_iface = underlay
                route_cmd = ["ip", "route", "replace", f"{remote_ip}/32"]
                if local_prefix and _remote_in_local_subnet(local_ip, remote_ip, local_prefix):
                    route_cmd.extend(["dev", route_iface])
                elif underlay_gateway:
                    route_cmd.extend(["via", underlay_gateway, "dev", route_iface])
                else:
                    route_cmd.extend(["dev", route_iface])
                # Drop the route into the device's VRF table when applicable.
                route_cmd.extend(vrf_args)
                try:
                    _container_ip(frr_manager, container_name, route_cmd)
                    logger.debug("[VXLAN] Added host route to remote endpoint %s (%s)", remote_ip, " ".join(route_cmd))
                except Exception as exc:
                    # If provided gateway failed, fall back to default route lookup.
                    # The default-route lookup also has to be VRF-scoped.
                    try:
                        route_result = container.exec_run(["ip", "route", "show"] + vrf_args + ["default"])
                        route_output = route_result.output.decode("utf-8", errors="ignore") if isinstance(route_result.output, bytes) else str(route_result.output)
                        gateway = None
                        for line in route_output.split('\n'):
                            if 'default via' in line:
                                parts = line.split()
                                if 'via' in parts:
                                    idx = parts.index('via')
                                    if idx + 1 < len(parts):
                                        gateway = parts[idx + 1]
                                        break
                        if gateway:
                            _container_ip(frr_manager, container_name, ["ip", "route", "replace", f"{remote_ip}/32", "via", gateway, "dev", route_iface] + vrf_args)
                            logger.debug("[VXLAN] Added host route to remote endpoint %s via gateway %s (fallback)", remote_ip, gateway)
                        else:
                            logger.warning("[VXLAN] Could not determine gateway for remote endpoint %s: %s", remote_ip, exc)
                    except Exception as route_exc:
                        logger.warning("[VXLAN] Failed to add route to remote endpoint %s: %s", remote_ip, route_exc)
    except Exception as check_exc:
        logger.warning("[VXLAN] Could not check existing routes for remote endpoint %s: %s", remote_ip, check_exc)
    
    # Configure ARP and FDB entries for remote VXLAN peers to fix INCOMPLETE ARP issues
    # This is required for proper VXLAN traffic forwarding
    # The MAC address should ideally come from EVPN Type-2 routes, but can be configured manually
    try:
        # Get bridge name for this VNI
        bridge_name = f"br{vni}"
        
        # Check if remote peer MAC is provided in config (for manual configuration)
        # Format: {"remote_peers": ["192.168.250.1"], "remote_peer_macs": {"192.168.250.1": "24:5d:92:a7:65:06"}}
        remote_peer_macs = vxlan_config.get("remote_peer_macs", {}) if vxlan_config else {}
        remote_peer_svi_ips = vxlan_config.get("remote_peer_svi_ips", {}) if vxlan_config else {}
        
        # Try to get MAC and SVI IP for this remote peer
        remote_mac = remote_peer_macs.get(remote_ip)
        remote_svi_ip = remote_peer_svi_ips.get(remote_ip)
        
        # If not provided, try to derive remote SVI IP from local SVI IP pattern
        # Pattern: If local SVI is 192.255.0.100, remote SVI is typically 192.255.0.101
        if not remote_svi_ip:
            try:
                import ipaddress
                # Get local SVI IP from bridge (if configured)
                try:
                    container = frr_manager.client.containers.get(container_name)
                    ip_result = container.exec_run(["ip", "addr", "show", bridge_name])
                    ip_output = ip_result.output.decode("utf-8", errors="ignore") if isinstance(ip_result.output, bytes) else str(ip_result.output)
                    # Extract IP from output (e.g., "inet 192.255.0.100/24")
                    for line in ip_output.split('\n'):
                        if 'inet ' in line and bridge_name in line:
                            parts = line.strip().split()
                            if len(parts) >= 2:
                                local_svi_ip_str = parts[1].split('/')[0]  # Remove /24
                                local_svi_obj = ipaddress.IPv4Address(local_svi_ip_str)
                                # Derive remote SVI by incrementing last octet by 1
                                remote_svi_obj = ipaddress.IPv4Address(int(local_svi_obj) + 1)
                                remote_svi_ip = str(remote_svi_obj)
                                logger.info("[VXLAN] Derived remote SVI IP %s from local SVI IP %s", remote_svi_ip, local_svi_ip_str)
                                break
                except Exception as derive_exc:
                    logger.debug("[VXLAN] Could not derive remote SVI IP: %s", derive_exc)
            except Exception as ip_parse_exc:
                logger.debug("[VXLAN] Could not parse IP addresses: %s", ip_parse_exc)
        
        # Try to query EVPN Type-2 routes to extract remote SVI IPs and MACs
        # First, try to get remote SVI IP from EVPN Type-2 MAC/IP routes if not provided
        if not remote_svi_ip:
            try:
                container = frr_manager.client.containers.get(container_name)
                evpn_result = container.exec_run(["vtysh", "-c", "show bgp l2vpn evpn route type macip"])
                evpn_output = evpn_result.output.decode("utf-8", errors="ignore") if isinstance(evpn_result.output, bytes) else str(evpn_result.output)
                
                # Parse EVPN Type-2 MAC/IP routes to find remote SVI IPs
                # Format: [2]:[EthTag]:[48]:[MAC]:[32]:[IP]
                # Example: [2]:[0]:[48]:[aa:bb:cc:00:13:88]:[32]:[20.0.0.100]
                for line in evpn_output.split('\n'):
                    if '[2]:' in line and '[32]:' in line:
                        # Try to extract IP address from Type-2 MAC/IP route
                        parts = line.split()
                        for part in parts:
                            if '[' in part and ']' in part and ':' in part:
                                route_str = part.strip('[]')
                                route_parts = route_str.split(':')
                                
                                # Type-2 route with IP: [2]:[EthTag]:[48]:[MAC]:[32]:[IP]
                                if len(route_parts) >= 12 and route_parts[0] == '2' and route_parts[2] == '48' and route_parts[9] == '32':
                                    try:
                                        # IPv4 address is at positions 10-13
                                        route_ip = '.'.join(route_parts[10:14])
                                        # Extract MAC address (positions 3-8)
                                        mac_octets = route_parts[3:9]
                                        if len(mac_octets) == 6:
                                            route_mac = ':'.join(f"{int(octet, 16):02x}" for octet in mac_octets)
                                            # This is a remote SVI IP (not local)
                                            # Check if it's different from local SVI IP
                                            try:
                                                container = frr_manager.client.containers.get(container_name)
                                                ip_result = container.exec_run(["ip", "addr", "show", bridge_name])
                                                ip_output = ip_result.output.decode("utf-8", errors="ignore") if isinstance(ip_result.output, bytes) else str(ip_result.output)
                                                is_local = False
                                                for ip_line in ip_output.split('\n'):
                                                    if 'inet ' in ip_line and route_ip in ip_line:
                                                        is_local = True
                                                        break
                                                
                                                if not is_local:
                                                    remote_svi_ip = route_ip
                                                    remote_mac = route_mac
                                                    logger.info("[VXLAN] Found remote SVI IP %s with MAC %s from EVPN Type-2 route", remote_svi_ip, remote_mac)
                                                    break
                                            except Exception:
                                                # If we can't check, assume it's remote
                                                remote_svi_ip = route_ip
                                                remote_mac = route_mac
                                                logger.info("[VXLAN] Found remote SVI IP %s with MAC %s from EVPN Type-2 route", remote_svi_ip, remote_mac)
                                                break
                                    except (ValueError, IndexError):
                                        continue
                        if remote_svi_ip:
                            break
            except Exception as evpn_query_exc:
                logger.debug("[VXLAN] Could not query EVPN routes for remote SVI IP: %s", evpn_query_exc)
        
        # Try to query EVPN Type-2 routes for MAC address if we have remote SVI IP but not MAC
        if not remote_mac and remote_svi_ip:
            try:
                # Query EVPN routes to get MAC address for the remote SVI IP
                container = frr_manager.client.containers.get(container_name)
                evpn_result = container.exec_run(["vtysh", "-c", "show bgp l2vpn evpn route type macip"])
                evpn_output = evpn_result.output.decode("utf-8", errors="ignore") if isinstance(evpn_result.output, bytes) else str(evpn_result.output)
                
                # Parse EVPN output to find MAC for remote SVI IP
                # EVPN Type-2 route format: [2]:[EthTag]:[MAClen]:[MAC]:[IPlen]:[IP]
                for line in evpn_output.split('\n'):
                    # Look for lines containing the remote SVI IP
                    if remote_svi_ip.split('/')[0] in line:
                        # Try to extract MAC address from the route
                        parts = line.split()
                        for part in parts:
                            if '[' in part and ']' in part and ':' in part:
                                route_str = part.strip('[]')
                                route_parts = route_str.split(':')
                                
                                # Type-2 route with IP: [2]:[EthTag]:[48]:[MAC]:[32]:[IP]
                                if len(route_parts) >= 12 and route_parts[0] == '2' and route_parts[2] == '48' and route_parts[9] == '32':
                                    try:
                                        # MAC is at positions 3-8 (6 octets)
                                        mac_octets = route_parts[3:9]
                                        if len(mac_octets) == 6:
                                            # Convert hex to MAC format
                                            route_mac = ':'.join(f"{int(octet, 16):02x}" for octet in mac_octets)
                                            # Verify this route is for the remote SVI IP
                                            route_ip = '.'.join(route_parts[10:14])
                                            if route_ip == remote_svi_ip.split('/')[0]:
                                                remote_mac = route_mac
                                                logger.info("[VXLAN] Found MAC %s for remote SVI IP %s from EVPN routes", remote_mac, remote_svi_ip)
                                                break
                                    except (ValueError, IndexError) as parse_exc:
                                        continue
                        if remote_mac:
                            break
            except Exception as evpn_query_exc:
                logger.debug("[VXLAN] Could not query EVPN routes for MAC: %s", evpn_query_exc)
        
        # If MAC still not found, try to query EVPN MAC table directly
        if not remote_mac and remote_svi_ip:
            try:
                container = frr_manager.client.containers.get(container_name)
                # Query EVPN MAC table for the VNI
                evpn_mac_result = container.exec_run(["vtysh", "-c", f"show evpn mac vni {vni}"])
                evpn_mac_output = evpn_mac_result.output.decode("utf-8", errors="ignore") if isinstance(evpn_mac_result.output, bytes) else str(evpn_mac_result.output)
                
                # Parse MAC table to find remote MACs
                # Format: MAC               Type   Flags Intf/Remote ES/VTEP            VLAN  Seq #'s
                #         24:5d:92:a7:65:06 remote      192.168.0.1                          0/0
                # Note: The VTEP shown here is the BGP next-hop, not the actual VTEP IP
                # We need to get the actual VTEP IP from the Type-3 route
                for line in evpn_mac_output.split('\n'):
                    if 'remote' in line.lower():
                        # Try to extract MAC address (first column)
                        parts = line.split()
                        if len(parts) >= 1:
                            mac_candidate = parts[0].strip()
                            # Validate MAC format (xx:xx:xx:xx:xx:xx)
                            if len(mac_candidate.split(':')) == 6:
                                remote_mac = mac_candidate
                                logger.info("[VXLAN] Found MAC %s from EVPN MAC table", remote_mac)
                                break
            except Exception as evpn_mac_exc:
                logger.debug("[VXLAN] Could not query EVPN MAC table: %s", evpn_mac_exc)
        
        # Get the actual VTEP IP from Type-3 route OrigIP field (not BGP next-hop)
        # Type-3 route format: [3]:[EthTag]:[IPlen]:[OrigIP] where OrigIP is the actual VTEP IP
        # BGP next-hop is the route's next-hop (e.g., BGP neighbor IP), not the VTEP IP
        actual_vtep_ip = remote_ip  # Default to remote_ip from config
        bgp_next_hop = None  # BGP next-hop for the EVPN route
        
        # First, try to get BGP next-hop from Type-2 or Type-3 routes and use it as VTEP IP
        # The BGP next-hop is the remote VTEP IP as advertised by the peer
        try:
            container = frr_manager.client.containers.get(container_name)
            import re
            
            # Try to get BGP next-hop from Type-2 route JSON output (most reliable)
            if remote_svi_ip:
                try:
                    evpn_type2_json_result = container.exec_run(["vtysh", "-c", f"show bgp l2vpn evpn route type macip {remote_svi_ip.split('/')[0]} json"])
                    evpn_type2_json_output = evpn_type2_json_result.output.decode("utf-8", errors="ignore") if isinstance(evpn_type2_json_result.output, bytes) else str(evpn_type2_json_result.output)
                    
                    if evpn_type2_json_output:
                        import json
                        try:
                            route_json = json.loads(evpn_type2_json_output)
                            # Look for BGP next-hop in the route JSON (this is the VTEP IP)
                            for rd_key, rd_value in route_json.items():
                                if isinstance(rd_value, list):
                                    for route_entry in rd_value:
                                        # Check for BGP next-hop (nexthops field)
                                        nexthops = route_entry.get("nexthops") or route_entry.get("nexthop") or []
                                        if isinstance(nexthops, list) and len(nexthops) > 0:
                                            # Get the first next-hop IP
                                            next_hop_entry = nexthops[0] if isinstance(nexthops[0], dict) else nexthops[0]
                                            if isinstance(next_hop_entry, dict):
                                                next_hop_ip = next_hop_entry.get("ip") or next_hop_entry.get("nexthop")
                                            else:
                                                next_hop_ip = str(next_hop_entry) if isinstance(next_hop_entry, str) else None
                                            
                                            if next_hop_ip and next_hop_ip != local_ip and next_hop_ip != '0.0.0.0':
                                                bgp_next_hop = next_hop_ip
                                                actual_vtep_ip = bgp_next_hop
                                                logger.info("[VXLAN] Using BGP next-hop %s as remote VTEP IP from Type-2 route JSON", actual_vtep_ip)
                                                break
                                        # Fallback: check for next-hop in path_info
                                        elif "path_info" in route_entry:
                                            path_info = route_entry["path_info"]
                                            if isinstance(path_info, list) and len(path_info) > 0:
                                                path_entry = path_info[0]
                                                if isinstance(path_entry, dict):
                                                    next_hop_ip = path_entry.get("nexthop") or path_entry.get("ip")
                                                    if next_hop_ip and next_hop_ip != local_ip and next_hop_ip != '0.0.0.0':
                                                        bgp_next_hop = next_hop_ip
                                                        actual_vtep_ip = bgp_next_hop
                                                        logger.info("[VXLAN] Using BGP next-hop %s as remote VTEP IP from Type-2 route JSON path_info", actual_vtep_ip)
                                                        break
                                    if actual_vtep_ip != remote_ip and actual_vtep_ip != local_ip:
                                        break
                        except json.JSONDecodeError:
                            pass  # Fall back to text parsing
                except Exception:
                    pass  # Fall back to text parsing
            
            # Fallback: Try text parsing of Type-2 route output to get BGP next-hop
            if actual_vtep_ip == remote_ip or actual_vtep_ip is None:
                if remote_svi_ip:
                    evpn_type2_result = container.exec_run(["vtysh", "-c", f"show bgp l2vpn evpn route type macip {remote_svi_ip.split('/')[0]}"])
                    evpn_type2_output = evpn_type2_result.output.decode("utf-8", errors="ignore") if isinstance(evpn_type2_result.output, bytes) else str(evpn_type2_result.output)
                    
                    # Look for BGP next-hop in the route output
                    # Format: "192.168.0.1" in the "Next Hop" column or after "from"
                    for line in evpn_type2_output.split('\n'):
                        # Check for next-hop pattern: "192.168.0.1" after "from" or in next-hop column
                        # Format: "*>  [2]:[5000]:[48]:[MAC]  192.168.0.1  ..."
                        # Or: "from 192.168.0.1"
                        if 'from' in line.lower():
                            # Extract IP after "from"
                            from_match = re.search(r'from\s+(\d+\.\d+\.\d+\.\d+)', line, re.IGNORECASE)
                            if from_match:
                                candidate_next_hop = from_match.group(1)
                                if _is_plausible_vtep_ip(candidate_next_hop, local_ip=local_ip):
                                    bgp_next_hop = candidate_next_hop
                                    actual_vtep_ip = bgp_next_hop
                                    logger.info("[VXLAN] Using BGP next-hop %s as remote VTEP IP from Type-2 route", actual_vtep_ip)
                                    break
                        # Also check for IP in the Next Hop column (typically 2nd or 3rd column)
                        # Format: "*>  [2]:[5000]:[48]:[MAC]  192.168.0.1  ..."
                        parts = line.split()
                        if len(parts) >= 3 and ('*>' in parts or '>' in parts or '*' in parts):
                            # Look for IP address in the columns after the route prefix
                            for part in parts[1:]:
                                ip_match = re.match(r'^(\d+\.\d+\.\d+\.\d+)$', part)
                                if ip_match:
                                    candidate_next_hop = ip_match.group(1)
                                    if (candidate_next_hop != local_ip and 
                                        candidate_next_hop != remote_ip and
                                        _is_plausible_vtep_ip(candidate_next_hop, local_ip=local_ip)):
                                        if candidate_next_hop != '0.0.0.0':
                                            bgp_next_hop = candidate_next_hop
                                            actual_vtep_ip = bgp_next_hop
                                            logger.info("[VXLAN] Using BGP next-hop %s as remote VTEP IP from Type-2 route (column)", actual_vtep_ip)
                                            break
                            if actual_vtep_ip != remote_ip and actual_vtep_ip != local_ip:
                                break
            
            # Also try to get BGP next-hop from all Type-2 routes (in case remote_svi_ip route doesn't have it)
            if actual_vtep_ip == remote_ip or actual_vtep_ip is None:
                try:
                    evpn_all_type2_result = container.exec_run(["vtysh", "-c", "show bgp l2vpn evpn route type macip"])
                    evpn_all_type2_output = evpn_all_type2_result.output.decode("utf-8", errors="ignore") if isinstance(evpn_all_type2_result.output, bytes) else str(evpn_all_type2_result.output)
                    
                    # Look for BGP next-hop in route lines
                    for line in evpn_all_type2_output.split('\n'):
                        # Check for next-hop pattern: "192.168.0.1" after "from"
                        if 'from' in line.lower():
                            from_match = re.search(r'from\s+(\d+\.\d+\.\d+\.\d+)', line, re.IGNORECASE)
                            if from_match:
                                candidate_next_hop = from_match.group(1)
                                if (candidate_next_hop != local_ip and 
                                    candidate_next_hop != remote_ip and
                                    _is_plausible_vtep_ip(candidate_next_hop, local_ip=local_ip)):
                                    if candidate_next_hop != '0.0.0.0':
                                        bgp_next_hop = candidate_next_hop
                                        actual_vtep_ip = bgp_next_hop
                                        logger.info("[VXLAN] Using BGP next-hop %s as remote VTEP IP from Type-2 routes (all routes)", actual_vtep_ip)
                                        break
                        if actual_vtep_ip != remote_ip and actual_vtep_ip != local_ip:
                            break
                except Exception:
                    pass  # Continue to Type-3 route check
        except Exception:
            pass  # Continue to Type-3 route check
        
        # Try to get BGP next-hop from Type-3 route and use it as VTEP IP
        try:
            container = frr_manager.client.containers.get(container_name)
            evpn_result = container.exec_run(["vtysh", "-c", "show bgp l2vpn evpn route"])
            evpn_output = evpn_result.output.decode("utf-8", errors="ignore") if isinstance(evpn_result.output, bytes) else str(evpn_result.output)
            
            # Parse Type-3 routes to find the actual VTEP IP (OrigIP field) and BGP next-hop
            # Format: [3]:[EthTag]:[IPlen]:[OrigIP]
            # Example: [3]:[5000]:[32]:[192.168.250.1]  192.168.0.1 from 192.168.0.1
            # The OrigIP (192.168.250.1) is the actual VTEP IP, not the BGP next-hop (192.168.0.1)
            for line in evpn_output.split('\n'):
                if '[3]:' in line and (str(vni) in line or remote_ip.split('.')[0] in line):
                    # Try to extract OrigIP (actual VTEP IP) and BGP next-hop from Type-3 route
                    parts = line.split()
                    for i, part in enumerate(parts):
                        if '[3]:' in part:
                            # Extract OrigIP from the route prefix: [3]:[5000]:[32]:[192.168.250.1]
                            # The format has brackets around each component, so we need to parse carefully
                            import re
                            # Use regex to extract OrigIP: [3]:[EthTag]:[32]:[OrigIP]
                            # Pattern: [3]:[number]:[32]:[IP]
                            type3_match = re.search(r'\[3\]:\[(\d+)\]:\[32\]:\[(\d+\.\d+\.\d+\.\d+)\]', part)
                            if type3_match:
                                try:
                                    eth_tag = type3_match.group(1)
                                    orig_ip = type3_match.group(2)
                                    # CRITICAL: Verify this route is for the correct VNI
                                    # eth_tag is the VNI in the Type-3 route
                                    if str(eth_tag) != str(vni):
                                        logger.debug("[VXLAN] Type-3 route EthTag %s doesn't match VNI %s, skipping", eth_tag, vni)
                                        continue
                                    # OrigIP is the actual VTEP IP
                                    if (orig_ip != local_ip and 
                                        orig_ip != '0.0.0.0' and
                                        _is_plausible_vtep_ip(orig_ip, local_ip=local_ip)):
                                        actual_vtep_ip = orig_ip
                                        logger.info("[VXLAN] Found actual VTEP IP %s from Type-3 route OrigIP (VNI=%s, EthTag=%s)", actual_vtep_ip, vni, eth_tag)
                                        
                                        # Also extract BGP next-hop for reference
                                        for j in range(i, min(i+15, len(parts))):
                                            if j+2 < len(parts) and parts[j] == 'from':
                                                bgp_next_hop = parts[j+1]
                                                logger.info("[VXLAN] BGP next-hop is %s (not used as VTEP IP)", bgp_next_hop)
                                                break
                                        break
                                except (ValueError, IndexError, AttributeError):
                                    continue
                            # Fallback: try old parsing method if regex fails
                            else:
                                # Remove all brackets and split by colon
                                route_str = part.replace('[', '').replace(']', '')
                                route_parts = route_str.split(':')
                                if len(route_parts) >= 4 and route_parts[0] == '3':
                                    try:
                                        # IP length should be 32 for IPv4
                                        if route_parts[2] == '32':
                                            # IPv4 address (OrigIP) is at position 3
                                            orig_ip = route_parts[3]
                                            # OrigIP is the actual VTEP IP
                                            if (orig_ip != local_ip and 
                                                orig_ip != '0.0.0.0' and
                                                _is_plausible_vtep_ip(orig_ip, local_ip=local_ip)):
                                                actual_vtep_ip = orig_ip
                                                logger.info("[VXLAN] Found actual VTEP IP %s from Type-3 route OrigIP (fallback parsing)", actual_vtep_ip)
                                                
                                                # Also extract BGP next-hop for reference
                                                for j in range(i, min(i+15, len(parts))):
                                                    if j+2 < len(parts) and parts[j] == 'from':
                                                        bgp_next_hop = parts[j+1]
                                                        logger.info("[VXLAN] BGP next-hop is %s (not used as VTEP IP)", bgp_next_hop)
                                                        break
                                                break
                                    except (ValueError, IndexError):
                                        continue
                            # Fallback: try to get BGP next-hop if OrigIP extraction failed
                            if actual_vtep_ip == remote_ip or actual_vtep_ip is None:
                                for j in range(i, min(i+15, len(parts))):
                                    if j+2 < len(parts) and parts[j] == 'from':
                                        candidate_next_hop = parts[j+1]
                                        if (candidate_next_hop != local_ip and 
                                            candidate_next_hop != '0.0.0.0' and
                                            _is_plausible_vtep_ip(candidate_next_hop, local_ip=local_ip)):
                                            bgp_next_hop = candidate_next_hop
                                            # Only use BGP next-hop as fallback if OrigIP not found
                                            if actual_vtep_ip == remote_ip or actual_vtep_ip is None:
                                                actual_vtep_ip = bgp_next_hop
                                                logger.warning("[VXLAN] Using BGP next-hop %s as VTEP IP (OrigIP not found in Type-3 route)", actual_vtep_ip)
                                            break
                            if actual_vtep_ip != remote_ip and actual_vtep_ip != local_ip:
                                break
                    if actual_vtep_ip != remote_ip and actual_vtep_ip != local_ip:
                        break
        except Exception as vtep_exc:
            logger.debug("[VXLAN] Could not get BGP next-hop from Type-3 route: %s", vtep_exc)
        
        # Only use BGP next-hop as VTEP IP if we couldn't extract OrigIP from Type-3 routes
        # OrigIP is the actual VTEP IP, BGP next-hop is just the route's next-hop
        if bgp_next_hop and (actual_vtep_ip == remote_ip or actual_vtep_ip is None):
            actual_vtep_ip = bgp_next_hop
            logger.warning("[VXLAN] Using BGP next-hop %s as remote VTEP IP (OrigIP from Type-3 route not found)", actual_vtep_ip)
        
        # If we still don't have the actual VTEP IP from BGP next-hop, try to get it from EVPN VNI details
        # (This is a fallback - BGP next-hop should be the primary source)
        if actual_vtep_ip == remote_ip or actual_vtep_ip is None:
            try:
                container = frr_manager.client.containers.get(container_name)
                evpn_vni_result = container.exec_run(["vtysh", "-c", f"show evpn vni {vni} detail"])
                evpn_vni_output = evpn_vni_result.output.decode("utf-8", errors="ignore") if isinstance(evpn_vni_result.output, bytes) else str(evpn_vni_result.output)  # v0.5.259 (audit VXLAN-5): was `str(evpn_vni_output)` — self-reference → UnboundLocalError swallowed by outer except
                
                # Parse remote VTEPs from VNI details
                # Format: "Remote VTEPs for this VNI:" followed by lines like "192.255.0.1 flood: -"
                import re
                in_remote_vteps_section = False
                for line in evpn_vni_output.split('\n'):
                    if 'Remote VTEPs' in line:
                        in_remote_vteps_section = True
                        continue
                    if in_remote_vteps_section:
                        # Look for IP addresses in the line
                        ip_pattern = r'\b(?:\d{1,3}\.){3}\d{1,3}\b'
                        ips = re.findall(ip_pattern, line)
                        for ip in ips:
                            # Skip local VTEP, BGP next-hop, and remote_ip from config
                            if (ip != local_ip and 
                                (bgp_next_hop is None or ip != bgp_next_hop) and 
                                ip != remote_ip):
                                # This might be the actual remote VTEP
                                actual_vtep_ip = ip
                                logger.info("[VXLAN] Found actual VTEP IP %s from EVPN VNI remote VTEPs", actual_vtep_ip)
                                break
                        if actual_vtep_ip != remote_ip and actual_vtep_ip != local_ip:
                            break
            except Exception as vni_exc:
                logger.debug("[VXLAN] Could not get VTEP IP from EVPN VNI details: %s", vni_exc)
        
        # Ensure route exists to actual VTEP IP (if different from remote_ip)
        if actual_vtep_ip and actual_vtep_ip != remote_ip and actual_vtep_ip != local_ip:
            try:
                container = frr_manager.client.containers.get(container_name)
                # Check FRR routing table first
                has_protocol_route = False
                try:
                    frr_route_result = container.exec_run(["vtysh", "-c", f"show ip route {actual_vtep_ip}"])
                    frr_route_output = frr_route_result.output.decode("utf-8", errors="ignore") if isinstance(frr_route_result.output, bytes) else str(frr_route_result.output)
                    
                    protocol_keywords = ['ospf', 'bgp', 'isis', 'rip', 'eigrp']
                    for keyword in protocol_keywords:
                        if f'via "{keyword}"' in frr_route_output.lower() or f'Known via "{keyword}"' in frr_route_output:
                            has_protocol_route = True
                            logger.debug("[VXLAN] Route to actual VTEP %s exists via %s", actual_vtep_ip, keyword.upper())
                            break
                except Exception:
                    pass
                
                # Check kernel routing table
                route_check = container.exec_run(["ip", "route", "show", actual_vtep_ip])
                route_check_output = route_check.output.decode("utf-8", errors="ignore") if isinstance(route_check.output, bytes) else str(route_check.output)
                
                if not has_protocol_route and (not route_check_output.strip() or actual_vtep_ip not in route_check_output):
                    # No route exists, try to add one
                    try:
                        # Try direct route via underlay interface
                        _container_ip(frr_manager, container_name, ["ip", "route", "replace", f"{actual_vtep_ip}/32", "dev", underlay])
                        logger.info("[VXLAN] Added route to actual VTEP IP %s via %s", actual_vtep_ip, underlay)
                    except Exception:
                        # If direct route fails, try via gateway
                        try:
                            route_result = container.exec_run(["ip", "route", "show", "default"])
                            route_output = route_result.output.decode("utf-8", errors="ignore") if isinstance(route_result.output, bytes) else str(route_result.output)
                            gateway = None
                            for line in route_output.split('\n'):
                                if 'default via' in line:
                                    parts = line.split()
                                    if 'via' in parts:
                                        idx = parts.index('via')
                                        if idx + 1 < len(parts):
                                            gateway = parts[idx + 1]
                                            break
                            if gateway:
                                _container_ip(frr_manager, container_name, ["ip", "route", "replace", f"{actual_vtep_ip}/32", "via", gateway, "dev", underlay])
                                logger.info("[VXLAN] Added route to actual VTEP IP %s via gateway %s", actual_vtep_ip, gateway)
                        except Exception:
                            logger.debug("[VXLAN] Could not add route to actual VTEP IP %s (non-critical)", actual_vtep_ip)
            except Exception:
                pass  # Non-critical
        
        # Configure ARP entry for remote VTEP IP on underlay interface
        # This is CRITICAL for VXLAN encapsulation to work
        # The remote VTEP IP (e.g., 192.168.250.1) needs to be reachable on the underlay
        try:
            container = frr_manager.client.containers.get(container_name)
            # Check current ARP status
            neigh_result = container.exec_run(["ip", "neigh", "show", "dev", underlay])
            neigh_output = neigh_result.output.decode("utf-8", errors="ignore") if isinstance(neigh_result.output, bytes) else str(neigh_result.output)
            
            vtep_arp_resolved = False
            for line in neigh_output.split('\n'):
                if actual_vtep_ip in line and ('REACHABLE' in line or 'PERMANENT' in line):
                    vtep_arp_resolved = True
                    logger.debug("[VXLAN] ARP for remote VTEP %s is already resolved", actual_vtep_ip)
                    break
            
            if not vtep_arp_resolved:
                # Try to get MAC from BGP next-hop (if available)
                vtep_mac = None
                if bgp_next_hop:
                    for line in neigh_output.split('\n'):
                        if bgp_next_hop in line and ('REACHABLE' in line or 'PERMANENT' in line):
                            parts = line.split()
                            # Find MAC address in ARP entry (format: "IP lladdr MAC ...")
                            for i, part in enumerate(parts):
                                if part == 'lladdr' and i+1 < len(parts):
                                    vtep_mac = parts[i+1]
                                    logger.info("[VXLAN] Using BGP next-hop MAC %s for remote VTEP %s", vtep_mac, actual_vtep_ip)
                                    break
                            if vtep_mac:
                                break
                
                # If we still don't have MAC, try to trigger ARP resolution
                if not vtep_mac:
                    try:
                        # Try to ping the actual VTEP IP to trigger ARP resolution
                        # This works if the route exists (which we ensured above)
                        ping_result = container.exec_run(["ping", "-c", "1", "-W", "1", actual_vtep_ip], timeout=3)
                        # Wait a bit for ARP to resolve
                        import time
                        time.sleep(0.5)
                        # Check ARP again
                        neigh_result2 = container.exec_run(["ip", "neigh", "show", "dev", underlay, actual_vtep_ip])
                        neigh_output2 = neigh_result2.output.decode("utf-8", errors="ignore") if isinstance(neigh_result2.output, bytes) else str(neigh_result2.output)
                        for line in neigh_output2.split('\n'):
                            if actual_vtep_ip in line and 'lladdr' in line:
                                parts = line.split()
                                for i, part in enumerate(parts):
                                    if part == 'lladdr' and i+1 < len(parts):
                                        vtep_mac = parts[i+1]
                                        logger.info("[VXLAN] Resolved MAC %s for remote VTEP %s via ping", vtep_mac, actual_vtep_ip)
                                        break
                                if vtep_mac:
                                    break
                    except Exception:
                        pass  # Ping might fail, continue
                
                # If we have MAC, add static ARP entry
                if vtep_mac:
                    try:
                        _container_ip(frr_manager, container_name, [
                            "ip", "neigh", "replace", actual_vtep_ip,
                            "lladdr", vtep_mac,
                            "dev", underlay,
                            "nud", "permanent"
                        ])
                        logger.info("[VXLAN] Configured static ARP entry for remote VTEP %s -> %s on %s", actual_vtep_ip, vtep_mac, underlay)
                    except Exception as arp_vtep_exc:
                        logger.warning("[VXLAN] Failed to configure ARP for remote VTEP %s: %s", actual_vtep_ip, arp_vtep_exc)
                else:
                    logger.warning("[VXLAN] Could not resolve ARP for remote VTEP %s on %s - VXLAN encapsulation may fail", actual_vtep_ip, underlay)
                    logger.warning("[VXLAN] Route to %s exists, but ARP resolution failed. Try: ip neigh add %s lladdr <MAC> dev %s nud permanent", actual_vtep_ip, actual_vtep_ip, underlay)
        except Exception as arp_check_exc:
            logger.debug("[VXLAN] Could not check/configure ARP for remote VTEP (non-critical): %s", arp_check_exc)
        
        # Note: actual_vtep_ip and bgp_next_hop are already extracted above from Type-3 routes
        
        if remote_mac and remote_svi_ip:
            # Determine SVI interface for ARP entries (VLAN subinterface if VLAN-aware, bridge otherwise)
            # This should match the SVI interface used above
            svi_interface_for_arp = bridge_name  # Default: use bridge
            if vlan_id and vlan_id > 0:
                # For VLAN-aware bridges, use VLAN subinterface for ARP entries (consistent with SVI)
                svi_interface_for_arp = f"vlan{vlan_id}"
                # Check if VLAN subinterface exists (it should if SVI was configured above)
                try:
                    container = frr_manager.client.containers.get(container_name)
                    check_result = container.exec_run(["ip", "link", "show", svi_interface_for_arp])
                    if check_result.returncode != 0:
                        # VLAN subinterface doesn't exist, fall back to bridge
                        svi_interface_for_arp = bridge_name
                        logger.debug("[VXLAN] VLAN subinterface %s not found, using bridge %s for ARP", f"vlan{vlan_id}", bridge_name)
                except Exception:
                    svi_interface_for_arp = bridge_name
            
            # Configure permanent ARP entry
            # CRITICAL: Delete any existing zebra-managed ARP entry first to remove NOARP flag
            # Zebra-managed ARP entries (proto zebra) prevent kernel forwarding
            try:
                remote_svi_ip_clean = remote_svi_ip.split('/')[0]
                container = frr_manager.client.containers.get(container_name)
                
                # Check if ARP entry exists with NOARP flag or proto zebra (zebra-managed)
                neigh_result = container.exec_run(["ip", "neigh", "show", "dev", svi_interface_for_arp])
                neigh_output = neigh_result.output.decode("utf-8", errors="ignore") if isinstance(neigh_result.output, bytes) else str(neigh_result.output)
                
                # Check each line for the specific IP and zebra management
                if remote_svi_ip_clean in neigh_output:
                    for line in neigh_output.split('\n'):
                        if remote_svi_ip_clean in line and ('NOARP' in line or 'proto zebra' in line or 'extern_learn' in line):
                            try:
                                # Delete existing zebra-managed entry
                                _container_ip(frr_manager, container_name, ["ip", "neigh", "del", remote_svi_ip_clean, "dev", svi_interface_for_arp])
                                logger.info("[VXLAN] ✅ Deleted existing zebra-managed ARP entry for %s (NOARP/proto zebra)", remote_svi_ip_clean)
                                # Wait a moment for deletion to complete
                                import time
                                time.sleep(0.1)
                            except Exception as del_exc:
                                logger.debug("[VXLAN] Could not delete zebra-managed ARP entry (may not exist): %s", del_exc)
                            break  # Only delete once
                
                # Create new ARP entry as kernel-managed (permanent, no proto zebra)
                # Use 'replace' to overwrite any existing entry (including zebra-managed ones)
                try:
                    _container_ip(frr_manager, container_name, [
                        "ip", "neigh", "replace", remote_svi_ip_clean,
                        "lladdr", remote_mac,
                        "dev", svi_interface_for_arp,
                        "nud", "permanent"
                    ])
                    logger.info("[VXLAN] ✅ Created/replaced kernel-managed ARP entry for %s -> %s on %s (permanent, no proto zebra)", remote_svi_ip_clean, remote_mac, svi_interface_for_arp)
                    
                    # Verify the entry was created correctly (not zebra-managed)
                    verify_result = container.exec_run(["ip", "neigh", "show", remote_svi_ip_clean, "dev", svi_interface_for_arp])
                    verify_output = verify_result.output.decode("utf-8", errors="ignore") if isinstance(verify_result.output, bytes) else str(verify_result.output)
                    if 'proto zebra' in verify_output or 'NOARP' in verify_output:
                        logger.warning("[VXLAN] ⚠️ ARP entry still zebra-managed after creation, zebra may be recreating it")
                    else:
                        logger.debug("[VXLAN] Verified ARP entry is kernel-managed (not proto zebra)")
                except Exception as arp_create_exc:
                    logger.warning("[VXLAN] Failed to create ARP entry for %s: %s", remote_svi_ip_clean, arp_create_exc)
            except Exception as arp_exc:
                logger.warning("[VXLAN] Failed to configure ARP entry for %s: %s", remote_svi_ip, arp_exc)
            
            # Configure FDB entry - need to find the VXLAN interface name
            try:
                # Find the VXLAN interface name (format: vx{vni}-{device_id})
                # Try to find it by querying interfaces
                vxlan_iface = None
                try:
                    container = frr_manager.client.containers.get(container_name)
                    vxlan_list = container.exec_run(["ip", "link", "show", "type", "vxlan"])
                    vxlan_output = vxlan_list.output.decode("utf-8", errors="ignore") if isinstance(vxlan_list.output, bytes) else str(vxlan_list.output)
                    for line in vxlan_output.split('\n'):
                        if f'vxlan id {vni}' in line.lower() or f'vx{vni}' in line.lower():
                            # Extract interface name (format: "NNN: ifname@...")
                            if ':' in line:
                                parts = line.split(':')
                                if len(parts) >= 2:
                                    candidate = parts[1].split('@')[0].strip()
                                    if candidate.startswith(f'vx{vni}') or f'vni{vni}' in candidate.lower():
                                        vxlan_iface = candidate
                                        break
                except Exception:
                    pass
                
                # Fallback: use the VXLAN interface name passed to this function
                if not vxlan_iface:
                    vxlan_iface = iface
                    logger.debug("[VXLAN] Using provided VXLAN interface name %s for FDB", vxlan_iface)
                
                # Get actual VTEP IP for FDB entry
                # Use the actual VTEP IP we extracted earlier, or try to extract it now
                fdb_dst_ip = None  # Initialize to None to ensure it's set
                if 'actual_vtep_ip' in locals() and actual_vtep_ip and actual_vtep_ip != remote_ip and actual_vtep_ip != local_ip and actual_vtep_ip != '0.0.0.0':
                    fdb_dst_ip = actual_vtep_ip
                    logger.debug("[VXLAN] Using extracted actual VTEP IP %s for FDB entry", fdb_dst_ip)
                else:
                    # If actual_vtep_ip is 0.0.0.0 or invalid, try to get from Type-3 route OrigIP
                    if 'actual_vtep_ip' in locals() and actual_vtep_ip == '0.0.0.0':
                        logger.warning("[VXLAN] actual_vtep_ip is 0.0.0.0, trying to extract from Type-3 route OrigIP")
                        try:
                            container = frr_manager.client.containers.get(container_name)
                            type3_result = container.exec_run(["vtysh", "-c", "show bgp l2vpn evpn route type multicast"])
                            type3_output = type3_result.output.decode("utf-8", errors="ignore") if isinstance(type3_result.output, bytes) else str(type3_result.output)
                            import re
                            # Look for OrigIP in Type-3 route: [3]:[5000]:[32]:[192.168.250.1]
                            for line in type3_output.split('\n'):
                                if '[3]:' in line and f'[{vni}]' in line:
                                    # Extract OrigIP from route prefix
                                    origip_match = re.search(r'\[3\]:\[(\d+)\]:\[32\]:\[(\d+\.\d+\.\d+\.\d+)\]', line)
                                    if origip_match:
                                        eth_tag = origip_match.group(1)
                                        orig_ip = origip_match.group(2)
                                        # CRITICAL: Verify this route is for the correct VNI
                                        if str(eth_tag) != str(vni):
                                            logger.debug("[VXLAN] Type-3 route EthTag %s doesn't match VNI %s, skipping", eth_tag, vni)
                                            continue
                                        if _is_plausible_vtep_ip(orig_ip, local_ip=local_ip):
                                            fdb_dst_ip = orig_ip
                                            actual_vtep_ip = orig_ip
                                            logger.info("[VXLAN] Extracted actual VTEP IP %s from Type-3 route OrigIP for FDB (VNI=%s)", fdb_dst_ip, vni)
                                            break
                        except Exception:
                            pass
                    # CRITICAL: Explicitly reject 0.0.0.0 as it's invalid for FDB entries
                    if not fdb_dst_ip or fdb_dst_ip == '0.0.0.0' or fdb_dst_ip == '::':
                        fdb_dst_ip = remote_ip
                        logger.warning("[VXLAN] Using remote_ip %s as FDB destination (actual VTEP IP not found, rejected 0.0.0.0)", fdb_dst_ip)
                    
                    # Final validation: ensure fdb_dst_ip is not 0.0.0.0 before using it
                    skip_fdb = False
                    if fdb_dst_ip == '0.0.0.0' or fdb_dst_ip == '::':
                        logger.error("[VXLAN] ❌ Invalid FDB destination IP %s, cannot create FDB entry", fdb_dst_ip)
                        fdb_dst_ip = remote_ip  # Use remote_ip as last resort
                        if fdb_dst_ip == '0.0.0.0':
                            logger.error("[VXLAN] ❌ remote_ip is also 0.0.0.0, skipping FDB entry creation")
                            skip_fdb = True  # Skip FDB entry creation if we can't determine valid VTEP IP
                
                # If we still don't have the correct VTEP IP, try to get it from Type-2 route details
                if fdb_dst_ip == remote_ip or fdb_dst_ip == bgp_next_hop or fdb_dst_ip == local_ip:
                    try:
                        container = frr_manager.client.containers.get(container_name)
                        # Query Type-2 route with details to get router ID
                        evpn_detail_result = container.exec_run(["vtysh", "-c", f"show bgp l2vpn evpn route type macip {remote_svi_ip_clean} json"])
                        evpn_detail_output = evpn_detail_result.output.decode("utf-8", errors="ignore") if isinstance(evpn_detail_result.output, bytes) else str(evpn_detail_result.output)
                        
                        # Try to extract router ID from the route
                        # If that fails, try to get from EVPN VNI remote VTEPs
                        evpn_vni_result = container.exec_run(["vtysh", "-c", f"show evpn vni {vni} detail"])
                        evpn_vni_output = evpn_vni_result.output.decode("utf-8", errors="ignore") if isinstance(evpn_vni_result.output, bytes) else str(evpn_vni_result.output)  # v0.5.259 (audit VXLAN-5): was `str(evpn_vni_output)` — self-reference → UnboundLocalError swallowed by outer except
                        
                        # Parse remote VTEPs from VNI details
                        # Format: "192.168.250.1 flood: HER" or "192.255.0.1 flood: -"
                        for line in evpn_vni_output.split('\n'):
                            if 'Remote VTEPs' in line or ('flood:' in line and remote_svi_ip_clean.split('.')[0] in line):
                                # Look for IP addresses in the line
                                import re
                                ip_pattern = r'\b(?:\d{1,3}\.){3}\d{1,3}\b'
                                ips = re.findall(ip_pattern, line)
                                for ip in ips:
                                    # Skip local VTEP and BGP next-hop
                                    if ip != local_ip and ip != bgp_next_hop and ip != remote_ip:
                                        # This might be the actual remote VTEP
                                        fdb_dst_ip = ip
                                        logger.info("[VXLAN] Using remote VTEP IP %s from EVPN VNI details for FDB", fdb_dst_ip)
                                        break
                                if fdb_dst_ip != remote_ip and fdb_dst_ip != bgp_next_hop:
                                    break
                    except Exception as vtep_extract_exc:
                        logger.debug("[VXLAN] Could not extract VTEP IP from route details: %s", vtep_extract_exc)
                
                # Final fallback: if FDB still points to BGP next-hop, try to use the remote_ip from config
                # But log a warning
                if fdb_dst_ip == bgp_next_hop:
                    logger.warning("[VXLAN] FDB entry will use BGP next-hop %s instead of actual VTEP IP - this may cause issues", bgp_next_hop)
                    # Try to use remote_ip from config as fallback
                    if remote_ip and remote_ip != bgp_next_hop:
                        fdb_dst_ip = remote_ip
                        logger.info("[VXLAN] Using remote_ip from config %s for FDB", fdb_dst_ip)
                
                # Check if FDB entry exists with wrong VTEP IP and delete it
                try:
                    container = frr_manager.client.containers.get(container_name)
                    fdb_result = container.exec_run(["bridge", "fdb", "show", "dev", vxlan_iface])
                    fdb_output = fdb_result.output.decode("utf-8", errors="ignore") if isinstance(fdb_result.output, bytes) else str(fdb_result.output)
                    
                    # Check if FDB entry exists for this MAC but with wrong destination
                    for line in fdb_output.split('\n'):
                        if remote_mac.lower() in line.lower() and 'dst' in line:
                            # Extract current destination IP
                            parts = line.split()
                            current_dst = None
                            for i, part in enumerate(parts):
                                if part == 'dst' and i+1 < len(parts):
                                    current_dst = parts[i+1]
                                    break
                            
                            # If destination is wrong (BGP next-hop instead of actual VTEP, or 0.0.0.0), delete it
                            # v0.5.259 (audit VXLAN-9): removed the
                            # hardcoded '192.168.0.1' literal — a
                            # specific dev-lab IP leaked into
                            # production code. Any customer whose
                            # legitimate remote VTEP was 192.168.0.1
                            # had their real FDB entry deleted on
                            # every apply, flapping the data path.
                            # `current_dst != fdb_dst_ip` is
                            # sufficient once the two intentional
                            # sentinels (bgp_next_hop, 0.0.0.0) are
                            # captured.
                            if current_dst and current_dst != fdb_dst_ip and (current_dst == bgp_next_hop or current_dst == '0.0.0.0'):
                                try:
                                    # Delete existing FDB entry
                                    del_cmd = ["bridge", "fdb", "del", remote_mac, "dev", vxlan_iface]
                                    if 'dst' in line:
                                        del_cmd.extend(["dst", current_dst])
                                    _container_ip(frr_manager, container_name, del_cmd)
                                    logger.info("[VXLAN] Deleted existing FDB entry with wrong/invalid VTEP %s", current_dst)
                                except Exception:
                                    pass  # Continue even if delete fails
                except Exception:
                    pass  # Continue even if FDB check fails
                
                # CRITICAL: Final validation before creating FDB entry - reject 0.0.0.0
                if skip_fdb or fdb_dst_ip == '0.0.0.0' or fdb_dst_ip == '::' or not fdb_dst_ip:
                    logger.error("[VXLAN] ❌ Cannot create FDB entry with invalid destination IP: %s", fdb_dst_ip)
                    # Skip FDB entry creation - already logged above
                else:
                    # Build FDB command - include VLAN tag if VLAN-aware mode is enabled
                    fdb_cmd = [
                        "bridge",
                        "fdb",
                        "add",
                        remote_mac,
                        "dev",
                        vxlan_iface,
                        "dst",
                        fdb_dst_ip,
                    ]
                    if vlan_id and vlan_id > 0:
                        fdb_cmd.extend(["vlan", str(vlan_id)])
                        logger.debug("[VXLAN] Adding FDB entry with VLAN %s for VLAN-aware VXLAN", vlan_id)
                    fdb_cmd.extend(["self", "permanent"])
                    _container_ip(frr_manager, container_name, fdb_cmd)
                    logger.info("[VXLAN] Configured FDB entry: %s -> %s via %s (permanent, VTEP: %s%s)", 
                               remote_mac, fdb_dst_ip, vxlan_iface, fdb_dst_ip, 
                               f", VLAN: {vlan_id}" if vlan_id and vlan_id > 0 else "")
                
                # Ensure kernel route exists to actual VTEP IP (for FDB destination)
                # This is CRITICAL for VXLAN encapsulation to work
                # Check both fdb_dst_ip and remote_ip to ensure routes exist
                vtep_ips_to_check = []
                if fdb_dst_ip and fdb_dst_ip != '0.0.0.0' and fdb_dst_ip != '::':
                    vtep_ips_to_check.append(fdb_dst_ip)
                if remote_ip and remote_ip not in vtep_ips_to_check and remote_ip != '0.0.0.0' and remote_ip != '::':
                    vtep_ips_to_check.append(remote_ip)
                
                for vtep_ip in vtep_ips_to_check:
                    try:
                        container = frr_manager.client.containers.get(container_name)
                        # First check FRR routing table (preferred - uses routing protocols)
                        frr_route_result = container.exec_run(["vtysh", "-c", f"show ip route {vtep_ip}"])
                        frr_route_output = frr_route_result.output.decode("utf-8", errors="ignore") if isinstance(frr_route_result.output, bytes) else str(frr_route_result.output)
                        
                        # Check if route exists in kernel table
                        route_check = container.exec_run(["ip", "route", "show", vtep_ip])
                        route_check_output = route_check.output.decode("utf-8", errors="ignore") if isinstance(route_check.output, bytes) else str(route_check.output)
                        
                        # If route exists in FRR but not in kernel, or no route at all, add kernel route
                        has_frr_route = vtep_ip in frr_route_output and ('ospf' in frr_route_output.lower() or 'bgp' in frr_route_output.lower() or 'isis' in frr_route_output.lower())
                        has_kernel_route = vtep_ip in route_check_output and route_check_output.strip()
                        
                        if not has_kernel_route:
                            # Try to extract next-hop from FRR route if available
                            next_hop = None
                            if has_frr_route:
                                # Parse FRR route output to get next-hop
                                for line in frr_route_output.split('\n'):
                                    if 'via' in line and 'dev' in line:
                                        parts = line.split()
                                        via_idx = parts.index('via') if 'via' in parts else -1
                                        dev_idx = parts.index('dev') if 'dev' in parts else -1
                                        if via_idx >= 0 and via_idx + 1 < len(parts):
                                            next_hop = parts[via_idx + 1]
                                            if dev_idx >= 0 and dev_idx + 1 < len(parts):
                                                dev = parts[dev_idx + 1]
                                                try:
                                                    _container_ip(frr_manager, container_name, ["ip", "route", "replace", f"{vtep_ip}/32", "via", next_hop, "dev", dev])
                                                    logger.info("[VXLAN] ✅ Added kernel route to VTEP IP %s via %s dev %s (from FRR route)", vtep_ip, next_hop, dev)
                                                    continue
                                                except Exception:
                                                    pass
                            
                            # Fallback: try direct route via underlay interface
                            try:
                                _container_ip(frr_manager, container_name, ["ip", "route", "replace", f"{vtep_ip}/32", "dev", underlay])
                                logger.info("[VXLAN] ✅ Added kernel route to VTEP IP %s via %s (direct)", vtep_ip, underlay)
                            except Exception as route_vtep_exc:
                                # If direct route fails, try via gateway
                                try:
                                    route_result = container.exec_run(["ip", "route", "show", "default"])
                                    route_output = route_result.output.decode("utf-8", errors="ignore") if isinstance(route_result.output, bytes) else str(route_result.output)
                                    gateway = None
                                    for line in route_output.split('\n'):
                                        if 'default via' in line:
                                            parts = line.split()
                                            if 'via' in parts:
                                                idx = parts.index('via')
                                                if idx + 1 < len(parts):
                                                    gateway = parts[idx + 1]
                                                    break
                                    if gateway:
                                        _container_ip(frr_manager, container_name, ["ip", "route", "replace", f"{vtep_ip}/32", "via", gateway, "dev", underlay])
                                        logger.info("[VXLAN] ✅ Added kernel route to VTEP IP %s via gateway %s dev %s", vtep_ip, gateway, underlay)
                                except Exception:
                                    logger.debug("[VXLAN] Could not add kernel route to VTEP IP %s (non-critical)", vtep_ip)
                    except Exception:
                        pass  # Non-critical
            except Exception as fdb_exc:
                logger.warning("[VXLAN] Failed to configure FDB entry for %s: %s", remote_mac, fdb_exc)
        else:
            # Log instructions for manual configuration or EVPN learning
            logger.info("[VXLAN] ARP/FDB entries for remote peer %s should be configured when EVPN Type-2 routes are received", remote_ip)
            logger.info("[VXLAN] Or configure manually in VXLAN config: remote_peer_macs and remote_peer_svi_ips")
            logger.info("[VXLAN] To fix INCOMPLETE ARP manually: ip neigh replace <remote_svi_ip> lladdr <remote_mac> dev %s nud permanent", bridge_name)
            logger.info("[VXLAN] And: bridge fdb add <remote_mac> dev %s dst %s", iface, remote_ip)
    except Exception as arp_fdb_exc:
        logger.debug("[VXLAN] ARP/FDB configuration note (non-critical): %s", arp_fdb_exc)


def configure_vxlan_arp_fdb_from_evpn(device_id: str, vxlan_config: Dict[str, Any], 
                                      container_name: str = None, frr_manager: Any = None) -> bool:
    """
    Configure ARP and FDB entries for remote VXLAN peers by querying EVPN Type-2 routes.
    This should be called after EVPN routes are received to automatically configure ARP/FDB.
    
    Args:
        device_id: Device ID
        vxlan_config: VXLAN configuration dict
        container_name: FRR container name (optional, will be derived if not provided)
        frr_manager: FRR Docker manager (optional, will be created if not provided)
    
    Returns:
        True if ARP/FDB entries were configured, False otherwise
    """
    try:
        if not frr_manager:
            from utils.frr_docker import FRRDockerManager
            frr_manager = FRRDockerManager()
        
        if not container_name:
            device_name = vxlan_config.get("device_name", f"device_{device_id}")
            container_name = frr_manager._get_container_name(device_id, device_name)
        
        # Get VXLAN config
        config = normalize_config(vxlan_config)
        vni = config.get("vni")
        remote_peers = config.get("remote_peers", [])
        
        if not vni or not remote_peers:
            logger.debug("[VXLAN ARP/FDB] Missing VNI or remote peers")
            return False
        
        bridge_name = f"br{vni}"
        remote_ip = remote_peers[0]  # Use first remote peer
        
        # Get VXLAN interface name
        ifname_seed = device_id.replace("-", "")
        vxlan_iface = config.get("vxlan_interface") or f"vx{vni}-{ifname_seed[:6]}"
        if len(vxlan_iface) > 15:
            vxlan_iface = vxlan_iface[:15]
        
        # Get local SVI IP to derive remote SVI IP
        # In VLAN-aware mode, SVI IP is on VLAN subinterface, not bridge
        container = frr_manager.client.containers.get(container_name)
        vlan_id = config.get("vlan_id")
        svi_interface = bridge_name  # Default: bridge
        if vlan_id and vlan_id > 0:
            svi_interface = f"vlan{vlan_id}"
            logger.debug("[VXLAN ARP/FDB] VLAN-aware mode: checking SVI IP on %s", svi_interface)
        
        ip_result = container.exec_run(["ip", "addr", "show", svi_interface])
        ip_output = ip_result.output.decode("utf-8", errors="ignore") if isinstance(ip_result.output, bytes) else str(ip_result.output)
        
        local_svi_ip_str = None
        for line in ip_output.split('\n'):
            if 'inet ' in line and svi_interface in line:
                parts = line.strip().split()
                if len(parts) >= 2:
                    local_svi_ip_str = parts[1].split('/')[0]
                    logger.debug("[VXLAN ARP/FDB] Found local SVI IP %s on %s", local_svi_ip_str, svi_interface)
                    break
        
        if not local_svi_ip_str:
            logger.debug("[VXLAN ARP/FDB] Local SVI IP not found on %s, trying bridge %s", svi_interface, bridge_name)
            # Fallback: try bridge if VLAN subinterface didn't have IP
            if svi_interface != bridge_name:
                ip_result = container.exec_run(["ip", "addr", "show", bridge_name])
                ip_output = ip_result.output.decode("utf-8", errors="ignore") if isinstance(ip_result.output, bytes) else str(ip_result.output)
                for line in ip_output.split('\n'):
                    if 'inet ' in line and bridge_name in line:
                        parts = line.strip().split()
                        if len(parts) >= 2:
                            local_svi_ip_str = parts[1].split('/')[0]
                            logger.debug("[VXLAN ARP/FDB] Found local SVI IP %s on bridge %s", local_svi_ip_str, bridge_name)
                            break
            if not local_svi_ip_str:
                logger.warning("[VXLAN ARP/FDB] Local SVI IP not found on %s or bridge %s", svi_interface, bridge_name)
                return False
        
        # Derive remote SVI IP.
        # v0.5.363 (audit vxlan-remote-svi-derive-v4-only, A4): pre-fix,
        # `remote_svi_obj = IPv4Address(int(local_svi) + 1)` had three
        # defects hidden behind the outer `except Exception: return
        # False` swallow:
        #   1. Hardcoded IPv4 — a dual-stack overlay with an IPv6 SVI
        #      raised IPv4Address(int) construction error and ARP+FDB
        #      never installed.
        #   2. No bounds check — a local SVI at `.255` produced `.256`
        #      which IPv4Address rejects.
        #   3. Point-to-point assumption — a 3-VTEP fabric with two
        #      remote peers still only derived one remote candidate.
        # Fix: use the family-aware ip_address, detect broadcast/max
        # overflow, and expose ALL derived candidates via a list so
        # downstream MAC lookup can try each remote peer. If the
        # operator wants explicit mapping, they can pass a
        # `remote_peer_svi_ips` map in the config; we honor it first.
        import ipaddress
        _explicit_map = config.get("remote_peer_svi_ips")
        _remote_svi_candidates = []
        try:
            local_svi_obj = ipaddress.ip_address(local_svi_ip_str)
        except (ValueError, ipaddress.AddressValueError) as _e:
            logger.warning(
                "[VXLAN ARP/FDB] v0.5.363: local SVI IP %r "
                "unparseable: %s", local_svi_ip_str, _e,
            )
            return False
        if isinstance(_explicit_map, dict) and _explicit_map:
            for _peer in remote_peers:
                _mapped = _explicit_map.get(_peer) or _explicit_map.get(str(_peer))
                if _mapped:
                    _remote_svi_candidates.append(str(_mapped))
        if not _remote_svi_candidates:
            # Derive by `+1` per family, guarding against overflow.
            _max = (
                int(ipaddress.IPv4Address("255.255.255.255"))
                if local_svi_obj.version == 4
                else int(ipaddress.IPv6Address("ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff"))
            )
            _next_int = int(local_svi_obj) + 1
            if _next_int > _max:
                logger.warning(
                    "[VXLAN ARP/FDB] v0.5.363: local SVI IP %s is at "
                    "family max; cannot derive remote SVI by +1. Pass "
                    "`remote_peer_svi_ips` in config to map peers.",
                    local_svi_ip_str,
                )
                return False
            try:
                _cls = (
                    ipaddress.IPv4Address if local_svi_obj.version == 4
                    else ipaddress.IPv6Address
                )
                _remote_svi_candidates.append(str(_cls(_next_int)))
            except (ValueError, ipaddress.AddressValueError):
                return False
        # Historical shape: downstream code expects a single
        # `remote_svi_ip`. Keep that for backward-compat but log the
        # additional candidates. A follow-up ship can extend the MAC
        # lookup loop below to iterate.
        remote_svi_ip = _remote_svi_candidates[0]
        if len(_remote_svi_candidates) > 1:
            logger.debug(
                "[VXLAN ARP/FDB] v0.5.363: multiple remote SVI "
                "candidates: %s — using first (%s); pass "
                "`remote_peer_svi_ips` to disambiguate.",
                _remote_svi_candidates, remote_svi_ip,
            )
        
        # Query EVPN Type-2 routes for MAC address
        evpn_result = container.exec_run(["vtysh", "-c", "show bgp l2vpn evpn route type macip"])
        evpn_output = evpn_result.output.decode("utf-8", errors="ignore") if isinstance(evpn_result.output, bytes) else str(evpn_result.output)
        
        remote_mac = None
        # Parse EVPN output to find MAC for remote SVI IP
        # Format: [2]:[EthTag]:[48]:[MAC]:[32]:[IP]
        # Example: [2]:[5000]:[48]:[24:5d:92:a7:65:06]:[32]:[10.0.0.101]
        import re
        # v0.5.263 (audit VXLAN-10): accept BOTH `[32]` (IPv4) and
        # `[128]` (IPv6) prefix lengths and match either an IPv4
        # dotted-quad or an IPv6 colon-separated address in the
        # capture group. Pre-fix, every Type-2 parser hardcoded
        # `[32]` — an IPv6 EVPN overlay's Type-2 routes were
        # silently ignored, so dual-stack overlays half-worked
        # (FDB populated for IPv4 hosts, no entries for IPv6 hosts).
        _EVPN_T2_RE = re.compile(
            r'\[2\]:\[(\d+)\]:\[48\]:\[([0-9a-fA-F:]+)\]:'
            r'\[(?:32|128)\]:\[([0-9a-fA-F:.]+)\]'
        )
        _EVPN_T2_FALLBACK_RE = re.compile(
            r'\[48\]:\[([0-9a-fA-F:]+)\]:\[(?:32|128)\]:\[([0-9a-fA-F:.]+)\]'
        )
        for line in evpn_output.split('\n'):
            if remote_svi_ip in line and '[2]:' in line:
                # Match Type-2 route with IP: [2]:[EthTag]:[48]:[MAC]:[32|128]:[IP]
                # Extract MAC and IP from route string.
                match = _EVPN_T2_RE.search(line)
                if match:
                    eth_tag = match.group(1)
                    mac_str = match.group(2)
                    ip_str = match.group(3)
                    if ip_str == remote_svi_ip:
                        # Convert MAC from hex format (24:5d:92:a7:65:06) to standard format
                        try:
                            mac_parts = mac_str.split(':')
                            if len(mac_parts) == 6:
                                remote_mac = ':'.join(f"{int(part, 16):02x}" for part in mac_parts)
                                logger.info("[VXLAN ARP/FDB] Found MAC %s for remote SVI IP %s from EVPN Type-2 route (EthTag=%s)", remote_mac, remote_svi_ip, eth_tag)
                                break
                        except (ValueError, IndexError) as e:
                            logger.debug("[VXLAN ARP/FDB] Failed to parse MAC from route: %s", e)
                            continue
                else:
                    # Fallback: try to extract MAC from route parts manually
                    # Format: [2]:[5000]:[48]:[24:5d:92:a7:65:06]:[32|128]:[<ip>]
                    parts = line.split()
                    for part in parts:
                        if '[2]:' in part and remote_svi_ip in part:
                            # Extract MAC from route string
                            route_match = _EVPN_T2_FALLBACK_RE.search(part)
                            if route_match:
                                mac_str = route_match.group(1)
                                ip_str = route_match.group(2)
                                if ip_str == remote_svi_ip:
                                    try:
                                        mac_parts = mac_str.split(':')
                                        if len(mac_parts) == 6:
                                            remote_mac = ':'.join(f"{int(p, 16):02x}" for p in mac_parts)
                                            logger.info("[VXLAN ARP/FDB] Found MAC %s for remote SVI IP %s from EVPN route (fallback)", remote_mac, remote_svi_ip)
                                            break
                                    except (ValueError, IndexError):
                                        continue
                    if remote_mac:
                        break
        
        if remote_mac and remote_svi_ip:
            # Determine SVI interface for ARP entries (VLAN subinterface if VLAN-aware, bridge otherwise)
            svi_interface_for_arp = bridge_name  # Default: bridge
            if vlan_id and vlan_id > 0:
                svi_interface_for_arp = f"vlan{vlan_id}"
                # Verify VLAN subinterface exists
                try:
                    check_result = container.exec_run(["ip", "link", "show", svi_interface_for_arp])
                    # Docker SDK uses exit_code, not returncode
                    exit_code = check_result.exit_code if hasattr(check_result, 'exit_code') else (check_result.returncode if hasattr(check_result, 'returncode') else 0)
                    if exit_code != 0:
                        logger.warning("[VXLAN ARP/FDB] VLAN subinterface %s not found, will try to create ARP on bridge %s", f"vlan{vlan_id}", bridge_name)
                        svi_interface_for_arp = bridge_name
                    else:
                        logger.debug("[VXLAN ARP/FDB] Using VLAN subinterface %s for ARP entries", svi_interface_for_arp)
                except Exception as check_exc:
                    logger.warning("[VXLAN ARP/FDB] Error checking VLAN subinterface %s: %s, using bridge", f"vlan{vlan_id}", check_exc)
                    svi_interface_for_arp = bridge_name
            
            # Configure permanent ARP entry
            # CRITICAL: Delete any existing zebra-managed ARP entry first on BOTH vlan100 AND br5000
            # Zebra might have created it on either interface
            interfaces_to_check = [svi_interface_for_arp]
            if vlan_id and vlan_id > 0 and svi_interface_for_arp == f"vlan{vlan_id}":
                # Also check bridge in case zebra created entry there
                interfaces_to_check.append(bridge_name)
            
            for iface in interfaces_to_check:
                try:
                    neigh_result = container.exec_run(["ip", "neigh", "show", "dev", iface])
                    neigh_output = neigh_result.output.decode("utf-8", errors="ignore") if isinstance(neigh_result.output, bytes) else str(neigh_result.output)
                    
                    # Check if ARP entry exists with NOARP flag or proto zebra (zebra-managed)
                    if remote_svi_ip in neigh_output:
                        for line in neigh_output.split('\n'):
                            if remote_svi_ip in line and ('NOARP' in line or 'proto zebra' in line or 'extern_learn' in line):
                                try:
                                    # Delete zebra-managed entry
                                    _container_ip(frr_manager, container_name, ["ip", "neigh", "del", remote_svi_ip, "dev", iface])
                                    logger.info("[VXLAN ARP/FDB] ✅ Deleted existing zebra-managed ARP entry for %s on %s", remote_svi_ip, iface)
                                    import time
                                    time.sleep(0.3)  # Give time for deletion to complete
                                    
                                    # CRITICAL: Also disable zebra from managing this ARP entry
                                    # Set sysctl to prevent zebra from learning/managing ARP on this interface
                                    try:
                                        _container_ip(frr_manager, container_name, ["sysctl", "-w", f"net.ipv4.conf.{iface}.arp_ignore=1"])
                                        _container_ip(frr_manager, container_name, ["sysctl", "-w", f"net.ipv4.conf.{iface}.arp_announce=2"])
                                        logger.debug("[VXLAN ARP/FDB] Disabled zebra ARP management on %s", iface)
                                    except Exception:
                                        pass  # sysctl might fail, but continue anyway
                                except Exception as del_exc:
                                    logger.warning("[VXLAN ARP/FDB] Failed to delete zebra ARP entry on %s: %s", iface, del_exc)
                                break
                except Exception as check_exc:
                    logger.debug("[VXLAN ARP/FDB] Error checking ARP on %s: %s", iface, check_exc)
            
            # Now create kernel-managed ARP entry on the correct interface
            try:
                _container_ip(frr_manager, container_name, [
                    "ip", "neigh", "replace", remote_svi_ip,
                    "lladdr", remote_mac,
                    "dev", svi_interface_for_arp,
                    "nud", "permanent"
                ])
                logger.info("[VXLAN ARP/FDB] ✅ Configured permanent ARP entry: %s -> %s on %s (kernel-managed)", remote_svi_ip, remote_mac, svi_interface_for_arp)
            except Exception as arp_exc:
                logger.warning("[VXLAN ARP/FDB] Failed to configure ARP entry: %s", arp_exc)
                return False
            
            # Configure FDB entry
            # Extract actual VTEP IP from EVPN Type-3 routes (OrigIP)
            try:
                # Get actual VTEP IP from Type-3 routes
                actual_vtep_ip = remote_ip  # Default to remote_ip from config
                try:
                    type3_result = container.exec_run(["vtysh", "-c", "show bgp l2vpn evpn route type multicast"])
                    type3_output = type3_result.output.decode("utf-8", errors="ignore") if isinstance(type3_result.output, bytes) else str(type3_result.output)
                    import re
                    # Look for OrigIP in Type-3 route: [3]:[5000]:[32]:[192.168.250.1]
                    # The route format can be: *>i [3]:[5000]:[32]:[192.168.250.1]
                    for line in type3_output.split('\n'):
                        if '[3]:' in line:
                            # Try multiple regex patterns to extract OrigIP
                            # Pattern 1: [3]:[5000]:[32]:[192.168.250.1]
                            origip_match = re.search(r'\[3\]:\[(\d+)\]:\[32\]:\[(\d+\.\d+\.\d+\.\d+)\]', line)
                            if not origip_match:
                                # Pattern 2: [3]:[5000]:[32]:[192.168.250.1] (with optional trailing characters)
                                origip_match = re.search(r'\[3\]:\[(\d+)\]:\[32\]:\[([0-9.]+)\]', line)
                            if origip_match:
                                route_vni = origip_match.group(1)
                                orig_ip = origip_match.group(2)
                                # Check if this route matches our VNI
                                if str(vni) == route_vni:
                                    # Get local IP to compare
                                    local_ip = config.get("local_ip", "")
                                    if _is_plausible_vtep_ip(orig_ip, local_ip=local_ip):
                                        actual_vtep_ip = orig_ip
                                        logger.info("[VXLAN ARP/FDB] Using actual VTEP IP %s from Type-3 route OrigIP for FDB (VNI %s)", actual_vtep_ip, route_vni)
                                        break
                except Exception:
                    logger.debug("[VXLAN ARP/FDB] Could not extract VTEP IP from Type-3 routes, using remote_ip %s", remote_ip)
                
                # Also check EVPN VNI details for remote VTEPs
                if actual_vtep_ip == remote_ip:
                    try:
                        evpn_vni_result = container.exec_run(["vtysh", "-c", f"show evpn vni {vni} detail"])
                        evpn_vni_output = evpn_vni_result.output.decode("utf-8", errors="ignore") if isinstance(evpn_vni_result.output, bytes) else str(evpn_vni_result.output)  # v0.5.259 (audit VXLAN-5): was `str(evpn_vni_output)` — self-reference → UnboundLocalError swallowed by outer except
                        import re
                        in_remote_vteps = False
                        for line in evpn_vni_output.split('\n'):
                            if 'Remote VTEPs' in line:
                                in_remote_vteps = True
                                continue
                            if in_remote_vteps:
                                ip_pattern = r'\b(?:\d{1,3}\.){3}\d{1,3}\b'
                                ips = re.findall(ip_pattern, line)
                                for ip in ips:
                                    local_ip = config.get("local_ip", "")
                                    if ip != local_ip and ip != remote_ip and ip != '0.0.0.0':
                                        actual_vtep_ip = ip
                                        logger.info("[VXLAN ARP/FDB] Using remote VTEP IP %s from EVPN VNI details for FDB", actual_vtep_ip)
                                        break
                                if actual_vtep_ip != remote_ip:
                                    break
                    except Exception:
                        pass
                
                # CRITICAL: Reject 0.0.0.0 as FDB destination
                if actual_vtep_ip == '0.0.0.0' or actual_vtep_ip == '::':
                    logger.error("[VXLAN ARP/FDB] ❌ Cannot create FDB entry with invalid VTEP IP: %s", actual_vtep_ip)
                    actual_vtep_ip = remote_ip  # Fallback to remote_ip
                    if actual_vtep_ip == '0.0.0.0':
                        logger.error("[VXLAN ARP/FDB] ❌ remote_ip is also 0.0.0.0, skipping FDB entry")
                        return False
                
                # Check if FDB entry exists with wrong VTEP IP and delete ALL of them
                # Need to delete entries with dst 0.0.0.0 or wrong VTEP IP
                try:
                    fdb_result = container.exec_run(["bridge", "fdb", "show", "dev", vxlan_iface])
                    fdb_output = fdb_result.output.decode("utf-8", errors="ignore") if isinstance(fdb_result.output, bytes) else str(fdb_result.output)
                    deleted_entries = []
                    for line in fdb_output.split('\n'):
                        if remote_mac.lower() in line.lower() and 'dst' in line:
                            parts = line.split()
                            current_dst = None
                            vlan_tag = None
                            # Extract destination IP
                            for i, part in enumerate(parts):
                                if part == 'dst' and i+1 < len(parts):
                                    current_dst = parts[i+1]
                                    break
                                if part == 'vlan' and i+1 < len(parts):
                                    try:
                                        vlan_tag = int(parts[i+1])
                                    except (ValueError, IndexError):
                                        pass
                            
                            # Delete if destination is wrong (0.0.0.0, wrong VTEP, or old remote_ip)
                            # CRITICAL: Always delete entries with dst 0.0.0.0 or ::, regardless of actual_vtep_ip
                            should_delete = False
                            if current_dst:
                                if current_dst == '0.0.0.0' or current_dst == '::':
                                    should_delete = True
                                    logger.info("[VXLAN ARP/FDB] Found FDB entry with invalid dst %s, will delete", current_dst)
                                elif current_dst != actual_vtep_ip and (current_dst == remote_ip or current_dst != actual_vtep_ip):
                                    # Only delete if we have a valid actual_vtep_ip and it's different
                                    if actual_vtep_ip and actual_vtep_ip != '0.0.0.0' and actual_vtep_ip != remote_ip:
                                        should_delete = True
                                        logger.info("[VXLAN ARP/FDB] Found FDB entry with wrong dst %s (expected %s), will delete", current_dst, actual_vtep_ip)
                            
                            if should_delete:
                                try:
                                    del_cmd = ["bridge", "fdb", "del", remote_mac, "dev", vxlan_iface, "dst", current_dst]
                                    if vlan_tag:
                                        del_cmd.extend(["vlan", str(vlan_tag)])
                                    del_cmd.extend(["self"])
                                    _container_ip(frr_manager, container_name, del_cmd)
                                    deleted_entries.append(f"{current_dst} (vlan {vlan_tag})" if vlan_tag else current_dst)
                                    logger.info("[VXLAN ARP/FDB] ✅ Deleted existing FDB entry with wrong VTEP %s", deleted_entries[-1])
                                    import time
                                    time.sleep(0.2)  # Give time for deletion to complete
                                except Exception as del_exc:
                                    logger.warning("[VXLAN ARP/FDB] Failed to delete FDB entry with dst %s: %s", current_dst, del_exc)
                    
                    if deleted_entries:
                        logger.info("[VXLAN ARP/FDB] Deleted %d FDB entry/entries with wrong VTEP: %s", len(deleted_entries), ", ".join(deleted_entries))
                except Exception as fdb_check_exc:
                    logger.warning("[VXLAN ARP/FDB] Error checking FDB entries: %s", fdb_check_exc)
                
                # Use 'replace' instead of 'add' to update existing entry if it exists
                fdb_cmd = [
                    "bridge",
                    "fdb",
                    "replace",
                    remote_mac,
                    "dev",
                    vxlan_iface,
                    "dst",
                    actual_vtep_ip,
                ]
                vlan_id = config.get("vlan_id")
                if vlan_id:
                    fdb_cmd.extend(["vlan", str(vlan_id)])
                fdb_cmd.extend(["self", "permanent"])
                _container_ip(frr_manager, container_name, fdb_cmd)
                logger.info(
                    "[VXLAN ARP/FDB] Configured FDB entry: %s -> %s via %s%s",
                    remote_mac,
                    actual_vtep_ip,
                    vxlan_iface,
                    f" (VLAN {vlan_id})" if vlan_id else "",
                )
                
                # CRITICAL: Configure ARP entry for remote VTEP on underlay interface
                # This is required for VXLAN encapsulation to work
                # The remote VTEP IP needs to be reachable on the underlay
                # Always configure underlay ARP if we have a valid VTEP IP (even if it matches remote_ip)
                # BUT: Skip if the VTEP IP is a loopback IP (127.x.x.x or same as BGP neighbor loopback)
                # to avoid interfering with BGP sessions
                if actual_vtep_ip and actual_vtep_ip != '0.0.0.0' and actual_vtep_ip != '::':
                    # Check if this is a loopback IP that might interfere with BGP
                    is_loopback = False
                    try:
                        # Check if it's a loopback range (127.x.x.x)
                        if actual_vtep_ip.startswith('127.'):
                            is_loopback = True
                        # Check if it matches BGP neighbor loopback IP (could interfere with BGP)
                        bgp_remote_loopback = config.get("bgp_remote_loopback_ip") or config.get("bgp_neighbor_ip")
                        if bgp_remote_loopback and actual_vtep_ip == bgp_remote_loopback:
                            logger.debug("[VXLAN ARP/FDB] Skipping underlay ARP for VTEP IP %s (matches BGP neighbor loopback, may interfere with BGP)", actual_vtep_ip)
                            is_loopback = True
                    except Exception:
                        pass
                    
                    if not is_loopback:
                        try:
                            # Get underlay interface from config
                            underlay_interface = config.get("underlay_interface")
                            if not underlay_interface:
                                # Try to find the interface that has the BGP neighbor IP
                                # This is typically the interface used for BGP peering
                                try:
                                    # Get BGP neighbor IP from config or try to derive it
                                    # Use the actual BGP neighbor IP on the underlay, not the loopback
                                    bgp_neighbor_ip = config.get("bgp_neighbor_ip") or remote_ip
                                    
                                    # First, try to find interface from route to BGP neighbor (more reliable)
                                    try:
                                        route_result = container.exec_run(["ip", "route", "get", bgp_neighbor_ip])
                                        route_output = route_result.output.decode("utf-8", errors="ignore") if isinstance(route_result.output, bytes) else str(route_result.output)
                                        
                                        # Extract interface from route output (e.g., "192.168.0.1 via 192.168.0.2 dev vlan20")
                                        import re
                                        route_match = re.search(r'dev\s+(\S+)', route_output)
                                        if route_match:
                                            underlay_interface = route_match.group(1)
                                            logger.debug("[VXLAN ARP/FDB] Found underlay interface %s from route to BGP neighbor %s", underlay_interface, bgp_neighbor_ip)
                                    except Exception:
                                        pass
                                    
                                    # If still not found, try route to actual VTEP IP
                                    if not underlay_interface:
                                        try:
                                            route_result = container.exec_run(["ip", "route", "get", actual_vtep_ip])
                                            route_output = route_result.output.decode("utf-8", errors="ignore") if isinstance(route_result.output, bytes) else str(route_result.output)
                                            
                                            import re
                                            route_match = re.search(r'dev\s+(\S+)', route_output)
                                            if route_match:
                                                underlay_interface = route_match.group(1)
                                                logger.debug("[VXLAN ARP/FDB] Found underlay interface %s from route to remote VTEP %s", underlay_interface, actual_vtep_ip)
                                        except Exception:
                                            pass
                                except Exception:
                                    pass
                            
                            if underlay_interface:
                                # Get MAC address for remote VTEP from BGP neighbor ARP entry
                                # The remote VTEP MAC is typically the same as the BGP neighbor MAC
                                vtep_mac = None
                                try:
                                    neigh_result = container.exec_run(["ip", "neigh", "show", "dev", underlay_interface])
                                    neigh_output = neigh_result.output.decode("utf-8", errors="ignore") if isinstance(neigh_result.output, bytes) else str(neigh_result.output)
                                    
                                    # Look for BGP neighbor IP or remote VTEP IP in ARP table.
                                    # v0.5.259 (audit VXLAN-12): pre-fix used
                                    # plain substring match, so BGP neighbor
                                    # `10.0.0.1` also matched lines for
                                    # `10.0.0.10`, `10.0.0.100`, `10.0.0.11`
                                    # etc. The first ARP line that happened
                                    # to contain the IP as a substring won,
                                    # and its MAC was installed as the
                                    # PERMANENT static ARP for the remote
                                    # VTEP → wrong destination MAC on every
                                    # outer VXLAN frame → underlay drops.
                                    # Word-boundary regex fixes it.
                                    _bgp_re = re.compile(rf'\b{re.escape(str(bgp_neighbor_ip))}\b')
                                    _vtep_re = re.compile(rf'\b{re.escape(str(actual_vtep_ip))}\b')
                                    for line in neigh_output.split('\n'):
                                        if _bgp_re.search(line) or _vtep_re.search(line):
                                            # Extract MAC address (format: "IP lladdr MAC ...")
                                            mac_match = re.search(r'lladdr\s+([0-9a-fA-F:]{17})', line)
                                            if mac_match:
                                                vtep_mac = mac_match.group(1)
                                                logger.debug("[VXLAN ARP/FDB] Found VTEP MAC %s from ARP table on %s", vtep_mac, underlay_interface)
                                                break
                                except Exception:
                                    pass
                                
                                # If we found the MAC, configure ARP entry for remote VTEP
                                if vtep_mac:
                                    try:
                                        # Delete any existing ARP entry for remote VTEP
                                        try:
                                            _container_ip(frr_manager, container_name, ["ip", "neigh", "del", actual_vtep_ip, "dev", underlay_interface])
                                        except Exception:
                                            pass
                                        
                                        # Create permanent ARP entry for remote VTEP
                                        _container_ip(frr_manager, container_name, [
                                            "ip", "neigh", "replace", actual_vtep_ip,
                                            "lladdr", vtep_mac,
                                            "dev", underlay_interface,
                                            "nud", "permanent"
                                        ])
                                        logger.info("[VXLAN ARP/FDB] ✅ Configured permanent ARP entry for remote VTEP %s -> %s on underlay interface %s", actual_vtep_ip, vtep_mac, underlay_interface)
                                    except Exception as vtep_arp_exc:
                                        logger.warning("[VXLAN ARP/FDB] Failed to configure ARP for remote VTEP %s: %s", actual_vtep_ip, vtep_arp_exc)
                                else:
                                    logger.debug("[VXLAN ARP/FDB] Could not find MAC for remote VTEP %s on underlay interface %s", actual_vtep_ip, underlay_interface)
                            else:
                                logger.debug("[VXLAN ARP/FDB] Underlay interface not found, skipping remote VTEP ARP configuration")
                        except Exception as vtep_arp_exc:
                            logger.debug("[VXLAN ARP/FDB] Error configuring remote VTEP ARP: %s", vtep_arp_exc)
                
                return True
            except Exception as fdb_exc:
                logger.warning("[VXLAN ARP/FDB] Failed to configure FDB entry: %s", fdb_exc)
                return False
        else:
            # Remote MAC not found for remote SVI IP, but we should still:
            # 1. Extract VTEP IP from Type-3 routes
            # 2. Try to find any remote MAC in the VNI from EVPN MAC table
            # 3. Delete incorrect FDB entries with dst 0.0.0.0
            logger.debug("[VXLAN ARP/FDB] Could not find MAC address for remote SVI IP %s in EVPN routes, trying alternative methods", remote_svi_ip)
            
            # Extract VTEP IP from Type-3 routes
            actual_vtep_ip = remote_ip  # Default to remote_ip from config
            try:
                type3_result = container.exec_run(["vtysh", "-c", "show bgp l2vpn evpn route type multicast"])
                type3_output = type3_result.output.decode("utf-8", errors="ignore") if isinstance(type3_result.output, bytes) else str(type3_result.output)
                import re
                for line in type3_output.split('\n'):
                    if '[3]:' in line:
                        origip_match = re.search(r'\[3\]:\[(\d+)\]:\[32\]:\[(\d+\.\d+\.\d+\.\d+)\]', line)
                        if origip_match:
                            eth_tag = origip_match.group(1)
                            orig_ip = origip_match.group(2)
                            # CRITICAL: Verify this route is for the correct VNI
                            if str(eth_tag) != str(vni):
                                continue
                            local_ip = config.get("local_ip", "")
                            if _is_plausible_vtep_ip(orig_ip, local_ip=local_ip):
                                actual_vtep_ip = orig_ip
                                logger.info("[VXLAN ARP/FDB] Extracted VTEP IP %s from Type-3 route OrigIP (VNI=%s)", actual_vtep_ip, vni)
                                break
            except Exception:
                logger.debug("[VXLAN ARP/FDB] Could not extract VTEP IP from Type-3 routes")
            
            # Try to find any remote MAC in the VNI from EVPN MAC table
            fallback_remote_mac = None
            try:
                evpn_mac_result = container.exec_run(["vtysh", "-c", f"show evpn mac vni {vni}"])
                evpn_mac_output = evpn_mac_result.output.decode("utf-8", errors="ignore") if isinstance(evpn_mac_result.output, bytes) else str(evpn_mac_result.output)
                
                # Parse MAC table to find any remote MAC
                # Format: MAC               Type   Flags Intf/Remote ES/VTEP            VLAN  Seq #'s
                #         24:5d:92:a7:65:06 remote      192.168.0.1                          0/0
                for line in evpn_mac_output.split('\n'):
                    if 'remote' in line.lower():
                        parts = line.split()
                        if len(parts) >= 1:
                            mac_candidate = parts[0].strip()
                            # Validate MAC format (xx:xx:xx:xx:xx:xx)
                            if len(mac_candidate.split(':')) == 6:
                                fallback_remote_mac = mac_candidate
                                logger.info("[VXLAN ARP/FDB] Found fallback remote MAC %s from EVPN MAC table for VNI %s", fallback_remote_mac, vni)
                                break
            except Exception as evpn_mac_exc:
                logger.debug("[VXLAN ARP/FDB] Could not query EVPN MAC table for fallback MAC: %s", evpn_mac_exc)
            
            # Delete incorrect FDB entries with dst 0.0.0.0, even if we don't have a MAC yet
            if actual_vtep_ip and actual_vtep_ip != '0.0.0.0' and actual_vtep_ip != remote_ip:
                try:
                    fdb_result = container.exec_run(["bridge", "fdb", "show", "dev", vxlan_iface])
                    fdb_output = fdb_result.output.decode("utf-8", errors="ignore") if isinstance(fdb_result.output, bytes) else str(fdb_result.output)
                    
                    deleted_count = 0
                    for line in fdb_output.split('\n'):
                        if 'dst' in line and ('0.0.0.0' in line or '::' in line):
                            # Extract MAC and VLAN from the line
                            parts = line.split()
                            mac_in_line = None
                            vlan_tag = None
                            current_dst = None
                            
                            for i, part in enumerate(parts):
                                if part == 'dst' and i+1 < len(parts):
                                    current_dst = parts[i+1]
                                if part == 'vlan' and i+1 < len(parts):
                                    try:
                                        vlan_tag = int(parts[i+1])
                                    except (ValueError, IndexError):
                                        pass
                            
                            # MAC is typically the first field
                            if len(parts) > 0:
                                mac_candidate = parts[0]
                                if len(mac_candidate.split(':')) == 6:
                                    mac_in_line = mac_candidate
                            
                            # Delete entry with dst 0.0.0.0
                            if mac_in_line and current_dst and (current_dst == '0.0.0.0' or current_dst == '::'):
                                try:
                                    del_cmd = ["bridge", "fdb", "del", mac_in_line, "dev", vxlan_iface, "dst", current_dst]
                                    if vlan_tag:
                                        del_cmd.extend(["vlan", str(vlan_tag)])
                                    del_cmd.extend(["self"])
                                    _container_ip(frr_manager, container_name, del_cmd)
                                    deleted_count += 1
                                    import time
                                    time.sleep(0.2)
                                except Exception:
                                    pass
                    
                    if deleted_count > 0:
                        logger.info("[VXLAN ARP/FDB] Deleted %d FDB entry/entries with invalid dst 0.0.0.0 for VNI %s", deleted_count, vni)
                except Exception as fdb_cleanup_exc:
                    logger.debug("[VXLAN ARP/FDB] Error cleaning up FDB entries: %s", fdb_cleanup_exc)
            
            # If we found a fallback MAC and valid VTEP IP, configure both ARP and FDB entries
            if fallback_remote_mac and actual_vtep_ip and actual_vtep_ip != '0.0.0.0' and actual_vtep_ip != '::':
                try:
                    # Configure ARP entry using fallback MAC
                    svi_interface_for_arp = bridge_name  # Default: bridge
                    if vlan_id and vlan_id > 0:
                        svi_interface_for_arp = f"vlan{vlan_id}"
                        # Verify VLAN subinterface exists
                        try:
                            check_result = container.exec_run(["ip", "link", "show", svi_interface_for_arp])
                            exit_code = check_result.exit_code if hasattr(check_result, 'exit_code') else (check_result.returncode if hasattr(check_result, 'returncode') else 0)
                            if exit_code != 0:
                                logger.warning("[VXLAN ARP/FDB] VLAN subinterface %s not found, will try to create ARP on bridge %s", f"vlan{vlan_id}", bridge_name)
                                svi_interface_for_arp = bridge_name
                        except Exception as check_exc:
                            logger.warning("[VXLAN ARP/FDB] Error checking VLAN subinterface %s: %s, using bridge", f"vlan{vlan_id}", check_exc)
                            svi_interface_for_arp = bridge_name
                    
                    # Delete any existing zebra-managed ARP entry first
                    interfaces_to_check = [svi_interface_for_arp]
                    if vlan_id and vlan_id > 0 and svi_interface_for_arp == f"vlan{vlan_id}":
                        interfaces_to_check.append(bridge_name)
                    
                    for iface in interfaces_to_check:
                        try:
                            neigh_result = container.exec_run(["ip", "neigh", "show", "dev", iface])
                            neigh_output = neigh_result.output.decode("utf-8", errors="ignore") if isinstance(neigh_result.output, bytes) else str(neigh_result.output)
                            
                            if remote_svi_ip in neigh_output:
                                for line in neigh_output.split('\n'):
                                    if remote_svi_ip in line and ('NOARP' in line or 'proto zebra' in line or 'extern_learn' in line or 'FAILED' in line):
                                        try:
                                            _container_ip(frr_manager, container_name, ["ip", "neigh", "del", remote_svi_ip, "dev", iface])
                                            logger.info("[VXLAN ARP/FDB] ✅ Deleted existing zebra-managed/failed ARP entry for %s on %s", remote_svi_ip, iface)
                                            import time
                                            time.sleep(0.3)
                                            
                                            # Disable zebra ARP management
                                            try:
                                                _container_ip(frr_manager, container_name, ["sysctl", "-w", f"net.ipv4.conf.{iface}.arp_ignore=1"])
                                                _container_ip(frr_manager, container_name, ["sysctl", "-w", f"net.ipv4.conf.{iface}.arp_announce=2"])
                                                logger.debug("[VXLAN ARP/FDB] Disabled zebra ARP management on %s", iface)
                                            except Exception:
                                                pass
                                        except Exception as del_exc:
                                            logger.warning("[VXLAN ARP/FDB] Failed to delete ARP entry on %s: %s", iface, del_exc)
                                        break
                        except Exception as check_exc:
                            logger.debug("[VXLAN ARP/FDB] Error checking ARP on %s: %s", iface, check_exc)
                    
                    # Create kernel-managed ARP entry using fallback MAC
                    try:
                        _container_ip(frr_manager, container_name, [
                            "ip", "neigh", "replace", remote_svi_ip,
                            "lladdr", fallback_remote_mac,
                            "dev", svi_interface_for_arp,
                            "nud", "permanent"
                        ])
                        logger.info("[VXLAN ARP/FDB] ✅ Configured permanent ARP entry using fallback MAC: %s -> %s on %s (kernel-managed)", remote_svi_ip, fallback_remote_mac, svi_interface_for_arp)
                    except Exception as arp_exc:
                        logger.warning("[VXLAN ARP/FDB] Failed to configure ARP entry with fallback MAC: %s", arp_exc)
                    
                    # Configure FDB entry using fallback MAC
                    fdb_cmd = [
                        "bridge",
                        "fdb",
                        "replace",
                        fallback_remote_mac,
                        "dev",
                        vxlan_iface,
                        "dst",
                        actual_vtep_ip,
                    ]
                    if vlan_id:
                        fdb_cmd.extend(["vlan", str(vlan_id)])
                    fdb_cmd.extend(["self", "permanent"])
                    _container_ip(frr_manager, container_name, fdb_cmd)
                    logger.info(
                        "[VXLAN ARP/FDB] Configured FDB entry using fallback MAC %s -> %s via %s%s (remote SVI IP %s MAC not found)",
                        fallback_remote_mac,
                        actual_vtep_ip,
                        vxlan_iface,
                        f" (VLAN {vlan_id})" if vlan_id else "",
                        remote_svi_ip
                    )
                    return True
                except Exception as fdb_fallback_exc:
                    logger.warning("[VXLAN ARP/FDB] Failed to configure FDB entry with fallback MAC: %s", fdb_fallback_exc)
            
            logger.warning("[VXLAN ARP/FDB] Could not configure FDB entry: remote MAC not found for SVI IP %s, and no fallback MAC available", remote_svi_ip)
            return False
            
    except Exception as exc:
        logger.warning("[VXLAN ARP/FDB] Failed to configure ARP/FDB from EVPN: %s", exc)
        return False


def _run_vtysh(frr_manager: Any, container_name: str, commands: List[str]) -> None:
    if not commands:
        return
    container = frr_manager.client.containers.get(container_name)
    payload = "\n".join(commands)
    exec_cmd = f"vtysh <<'EOF'\n{payload}\nEOF"
    result = container.exec_run(["bash", "-c", exec_cmd])
    if result.exit_code != 0:
        output = result.output.decode("utf-8", errors="ignore") if isinstance(result.output, bytes) else str(result.output)
        raise RuntimeError(f"vtysh command failed (code {result.exit_code}): {output.strip()}")


def _container_ip(frr_manager: Any, container_name: str, cmd: List[str]) -> None:
    container = frr_manager.client.containers.get(container_name)
    logger.debug("[VXLAN CMD][%s] %s", container_name, " ".join(cmd))
    result = container.exec_run(cmd)
    if result.exit_code != 0:
        output = result.output.decode("utf-8", errors="ignore") if isinstance(result.output, bytes) else str(result.output)
        raise RuntimeError(output.strip())


def _container_ip_exists(frr_manager: Any, container_name: str, iface: str) -> bool:
    container = frr_manager.client.containers.get(container_name)
    result = container.exec_run(["ip", "link", "show", iface])
    return result.exit_code == 0


def _interface_exists(interface: str) -> bool:
    if not interface:
        return False
    try:
        subprocess.run(
            ["ip", "link", "show", interface],
            capture_output=True,
            check=True,
            text=True,
        )
        return True
    except subprocess.CalledProcessError:
        return False

def _safe_delete_interface(interface: str) -> None:
    if not interface:
        return
    try:
        subprocess.run(
            ["ip", "link", "del", interface],
            capture_output=True,
            check=True,
            text=True,
        )
        logger.info("[VXLAN] Removed leftover interface %s", interface)
    except subprocess.CalledProcessError as exc:
        logger.debug(
            "[VXLAN] Attempted to delete %s but it was not present: %s",
            interface,
            (exc.stderr or "").strip() or exc,
        )


def _find_vxlan_interfaces_by_vni(
    vni: int,
    match_local: Optional[str] = None,
    match_remote: Optional[str] = None,
    match_underlay: Optional[str] = None,
    match_port: Optional[int] = None,
) -> List[str]:
    """Return interface names that already use the given VNI (optionally filtered)."""
    matches: List[str] = []
    for iface in _list_vxlan_interfaces():
        if iface.get("vni") != vni:
            continue
        if match_local and iface.get("local") and iface["local"] != match_local:
            continue
        if match_remote and iface.get("remote") and iface["remote"] != match_remote:
            continue
        if match_underlay and iface.get("underlay") and iface["underlay"] != match_underlay:
            continue
        if match_port and iface.get("dstport") and iface["dstport"] != match_port:
            continue
        matches.append(iface["name"])
    return matches


def _list_vxlan_interfaces() -> List[Dict[str, Any]]:
    """Parse `ip -d link show type vxlan` output into structured data."""
    try:
        proc = subprocess.run(
            ["ip", "-d", "link", "show", "type", "vxlan"],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError:
        return []

    interfaces: List[Dict[str, Any]] = []
    block: List[str] = []

    def _flush_block(lines: List[str]) -> None:
        if not lines:
            return
        header = lines[0]
        parts = header.split(":", 2)
        if len(parts) < 2:
            return
        name = parts[1].strip().split("@")[0]
        detail = " ".join(line.strip() for line in lines[1:])
        iface_info: Dict[str, Any] = {"name": name, "details": detail}
        vni_match = re.search(r"\bvxlan id (\d+)\b", detail)
        if vni_match:
            iface_info["vni"] = int(vni_match.group(1))
        local_match = re.search(r"\blocal ([0-9a-fA-F:\.]+)", detail)
        if local_match:
            iface_info["local"] = local_match.group(1)
        remote_match = re.search(r"\bremote ([0-9a-fA-F:\.]+)", detail)
        if remote_match:
            iface_info["remote"] = remote_match.group(1)
        underlay_match = re.search(r"\bdev ([\w\.\-]+)", detail)
        if underlay_match:
            iface_info["underlay"] = underlay_match.group(1)
        dstport_match = re.search(r"\bdstport (\d+)", detail)
        if dstport_match:
            iface_info["dstport"] = int(dstport_match.group(1))
        interfaces.append(iface_info)

    for line in proc.stdout.splitlines():
        if not line:
            continue
        if not line.startswith(" "):
            if block:
                _flush_block(block)
            block = [line]
        else:
            block.append(line)
    if block:
        _flush_block(block)
    return interfaces


def _extract_vlan_id(interface_name: Optional[str]) -> Optional[int]:
    if not interface_name:
        return None
    match = re.search(r"vlan(\d+)", interface_name)
    if match:
        try:
            return int(match.group(1))
        except ValueError:
            return None
    return None


def _run(cmd: List[str]) -> subprocess.CompletedProcess:
    logger.debug("[VXLAN CMD] %s", " ".join(cmd))
    return subprocess.run(cmd, check=True, capture_output=True, text=True)
