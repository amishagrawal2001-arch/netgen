"""
DHCP client/server lifecycle helpers for OSTG devices.
"""

import json
import logging
import os
import re
import shlex
import subprocess
import threading
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
from types import SimpleNamespace

import docker
from docker.errors import NotFound

import ipaddress

from utils import host_state
from utils.docker_outage import docker_reason
from utils.dpdk_bind_safety import CLIENT_ROUTE_METRIC
from utils.vlan_names import own_name

logger = logging.getLogger(__name__)

DHCLIENT_PID_DIR = "/run"
DHCLIENT_LEASE_DIR = "/var/lib/dhcp"
DNSMASQ_PID_DIR = "/run"
DNSMASQ_LEASE_DIR = "/var/lib/misc"
DNSMASQ_CONF_DIR = "/etc/dnsmasq.d"
DNSMASQ_LOG_DIR = "/var/log"

DHCP_CONTAINER_PREFIX = "ostg-dhcp"
DHCP_CLIENT_PREFIX = "dhcp-client"
DHCP_SERVER_PREFIX = "dhcp-server"
# Auto-resolve the FRR image used for DHCP containers — netgen-frr if
# locally available, ostg-frr as legacy fallback. Same logic as the
# FRRDockerManager so a rebrand-only deployment doesn't break here.
def _resolve_dhcp_image():
    explicit = (
        os.environ.get("NETGEN_DHCP_IMAGE")
        or os.environ.get("OSTG_DHCP_IMAGE")
        or os.environ.get("NETGEN_FRR_IMAGE")
        or os.environ.get("OSTG_FRR_IMAGE")
        or ""
    ).strip()
    if explicit:
        return explicit
    try:
        from utils.frr_docker import _resolve_frr_image
        return _resolve_frr_image()
    except Exception:
        return "ostg-frr:latest"

DHCP_DOCKER_IMAGE = _resolve_dhcp_image()


def _normalize_iface_name(interface: str) -> str:
    """Strip the ``@parent`` display suffix from an interface name.

    v0.5.221: several callers in ``run_tgen_server.py`` (notably
    ``apply_device`` at ~line 5537 and ``start_device`` at ~line
    2645) pass the DISPLAY form ``vlan200@ens2f0np0`` — that's the
    string ``ip link show`` prints for VLAN sub-interfaces, NOT the
    kernel interface name. The kernel form is just ``vlan200``,
    stored in ``iface_name_for_commands`` (see the pair at
    run_tgen_server.py:4375-4379). The display form exceeds
    ``IFNAMSIZ`` (16 bytes including NUL) and any
    ``if_nametoindex()`` lookup returns ``ENODEV`` — so dnsmasq's
    ``bind-interfaces`` fails to attach the raw socket and dnsmasq
    exits immediately after launch (returncode still 0 because the
    parent forked before the child died). Same failure mode for
    ``dhclient <iface>``.

    Fixing every call site would be 5+ edits scattered across
    apply_device / start_device / two /api/dhcp endpoints and would
    leave the entry points brittle to any future caller. Normalize
    at the boundary (``start_dhcp_client`` / ``start_dhcp_server`` /
    ``stop_dhcp_client`` / ``stop_dhcp_server``) so all callers are
    safe regardless of which form they pass. No-op for correctly-
    formed inputs.

    Operator symptom on JNPR-MAC-HWXVX1 2026-08-24: DHCP-server
    device on VLAN 200 showed ``dhcp_state="Server Down"`` in the
    DHCP status table even though ``docker ps`` reported the
    container as ``(healthy)``. The healthcheck (``exit 0``) doesn't
    know whether dnsmasq is alive; the monitor's per-container
    pgrep found no dnsmasq process because the launch had exited on
    ENODEV.
    """
    if not interface:
        return interface
    at_idx = interface.find("@")
    if at_idx > 0:
        return interface[:at_idx]
    return interface


def _iface_parent(interface: str, container=None) -> Optional[str]:
    """v0.5.287 (audit anchor-gateway-collision, fix B): return the
    parent physical NIC of a VLAN sub-interface, or None if
    ``interface`` is itself a parent (or the parent can't be
    determined).

    Uses ``ip link show <interface>`` — for a subif the header line
    reads ``56: vlan10@ens2f0np0: <...>`` and we lift the token after
    ``@``. For a parent physical NIC the header has no ``@``, so we
    return None (nothing to do).

    Used by cleanup on device delete: a prior no-VLAN DHCP-server
    device (or the v0.5.245-pre bug where server_ip==gateway) may
    have anchored an IP directly on the parent NIC. When the
    operator later reconfigures the device to a subif, cleanup
    only touches the subif and the parent-NIC anchor leaks
    forever — silently breaking every ARP path on that subnet
    for the next configured DHCP-server device on that host.
    """
    if not interface:
        return None
    try:
        _probe = _run_command(
            ["ip", "-o", "link", "show", interface],
            timeout=5, container=container,
        )
    except Exception:
        return None
    _out = (getattr(_probe, "stdout", "") or "").strip()
    if not _out:
        return None
    # Header form: "<idx>: <name>@<parent>: <flags> mtu ..." OR
    # "<idx>: <name>: <flags> mtu ..." (no parent = physical).
    # Split on the first ": " after the index to get "<name>[@<parent>]".
    try:
        _head = _out.split(":", 2)
        if len(_head) < 3:
            return None
        _nameline = _head[1].strip()
        if "@" not in _nameline:
            return None
        _, _, _parent = _nameline.partition("@")
        _parent = _parent.strip()
        # Sanity — must be non-empty, no whitespace, and different
        # from the child.
        if not _parent or _parent == interface or " " in _parent:
            return None
        return _parent
    except Exception:
        return None


def _ensure_paths(container=None) -> None:
    """Ensure filesystem paths exist for PID/config/lease files."""
    paths = [
        DHCLIENT_PID_DIR,
        DHCLIENT_LEASE_DIR,
        DNSMASQ_PID_DIR,
        DNSMASQ_LEASE_DIR,
        DNSMASQ_CONF_DIR,
        DNSMASQ_LOG_DIR,
    ]
    if container:
        for path in paths:
            try:
                _run_command(["mkdir", "-p", path], container=container, timeout=5)
            except Exception as exc:
                logger.warning("[DHCP] Failed to ensure path %s inside container: %s", path, exc)
    else:
        for path in paths:
            try:
                os.makedirs(path, exist_ok=True)
            except Exception as exc:
                logger.warning("[DHCP] Failed to ensure path %s: %s", path, exc)


def _command_exists(command: str, container=None) -> bool:
    """Return True if the given command exists (optionally inside container)."""
    if not command:
        return False
    try:
        quoted = shlex.quote(command)
        result = _run_command(
            ["/bin/sh", "-c", f"command -v {quoted} >/dev/null 2>&1"],
            timeout=5,
            container=container,
        )
        return result.returncode == 0
    except Exception as exc:
        logger.debug("[DHCP] Command check failed for %s: %s", command, exc)
        return False


def _derive_networks_from_pool(pool_start: str, pool_end: str) -> Optional[list]:
    """Return list of IPv4Network objects summarizing the DHCP pool range."""
    if not pool_start or not pool_end:
        return None
    try:
        start_ip = ipaddress.IPv4Address(pool_start)
        end_ip = ipaddress.IPv4Address(pool_end)
        return list(ipaddress.summarize_address_range(start_ip, end_ip))
    except Exception as exc:
        logger.warning("[DHCP] Failed to derive networks from pool %s-%s: %s", pool_start, pool_end, exc)
        return None


def _normalize_routes(route_values) -> Optional[list]:
    """Normalize user provided routes into IPv4Network list."""
    if not route_values:
        return None
    routes = []
    if isinstance(route_values, str):
        tokens = [token.strip() for token in route_values.replace(";", ",").split(",")]
    elif isinstance(route_values, (list, tuple, set)):
        tokens = []
        for item in route_values:
            if isinstance(item, str):
                tokens.extend([token.strip() for token in item.replace(";", ",").split(",")])
            else:
                tokens.append(item)
    else:
        tokens = [route_values]

    for token in tokens:
        if not token:
            continue
        try:
            network = ipaddress.ip_network(token, strict=False)
            if isinstance(network, ipaddress.IPv4Network):
                routes.append(network)
            else:
                logger.warning("[DHCP] Ignoring non-IPv4 route '%s'", token)
        except Exception as exc:
            logger.warning("[DHCP] Failed to parse gateway route '%s': %s", token, exc)
    return routes or None


def _normalize_gateway_tokens(route_values) -> Optional[list]:
    """Normalize gateway route values into a list of CIDR strings."""
    if not route_values:
        return None
    tokens = []
    if isinstance(route_values, str):
        tokens.extend([part.strip() for part in route_values.replace(";", ",").split(",")])
    elif isinstance(route_values, (list, tuple, set)):
        for item in route_values:
            if isinstance(item, str):
                tokens.extend([part.strip() for part in item.replace(";", ",").split(",")])
            else:
                tokens.append(str(item).strip())
    else:
        tokens.append(str(route_values).strip())
    normalized = [token for token in tokens if token]
    return normalized or None


def _truthy(value) -> bool:
    """Return True if value represents an affirmative boolean."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "enabled"}
    return False


def _normalize_additional_pools(raw_pools) -> list:
    """Normalize optional additional DHCP pool definitions into a list of dicts."""
    if not raw_pools:
        return []

    pools_input = raw_pools
    if isinstance(raw_pools, str):
        try:
            pools_input = json.loads(raw_pools)
        except Exception:
            return []
    elif isinstance(raw_pools, dict):
        pools_input = [raw_pools]
    elif isinstance(raw_pools, (tuple, set)):
        pools_input = list(raw_pools)

    pools: list = []
    for item in pools_input:
        if not isinstance(item, dict):
            continue
        start = item.get("pool_start") or item.get("start")
        end = item.get("pool_end") or item.get("end")
        if not start or not end:
            continue
        normalized = {
            "pool_start": str(start),
            "pool_end": str(end),
        }
        if item.get("pool_name") or item.get("name"):
            normalized["pool_name"] = str(item.get("pool_name") or item.get("name")).strip()
        if item.get("gateway"):
            normalized["gateway"] = str(item.get("gateway")).strip()
        if item.get("lease_time"):
            try:
                normalized["lease_time"] = int(item.get("lease_time"))
            except (TypeError, ValueError):
                normalized["lease_time"] = None
        gateway_routes = (
            item.get("gateway_route")
            or item.get("gateway_routes")
        )
        gateway_tokens = _normalize_gateway_tokens(gateway_routes)
        if gateway_tokens:
            normalized["gateway_route"] = gateway_tokens
        pools.append(normalized)
    return pools


def _collect_pool_networks(
    primary_start: Optional[str], primary_end: Optional[str], additional_pools: list
):
    """Gather IPv4Network objects for the base pool plus any additional pools."""
    networks = []
    base_networks = _derive_networks_from_pool(primary_start, primary_end)
    if base_networks:
        networks.extend(base_networks)
    for pool in additional_pools:
        extra = _derive_networks_from_pool(pool.get("pool_start"), pool.get("pool_end"))
        if extra:
            networks.extend(extra)
    return networks


def _collect_gateway_routes(dhcp_config: Dict, additional_pools: list) -> list:
    """Gather normalized gateway routes from primary and additional pool config."""
    routes = _normalize_routes(
        dhcp_config.get("gateway_route") or dhcp_config.get("gateway_routes")
    ) or []
    for pool in additional_pools:
        pool_routes = _normalize_routes(
            pool.get("gateway_route") or pool.get("gateway_routes")
        )
        if pool_routes:
            routes.extend(pool_routes)

    if not routes:
        return []

    unique = []
    seen = set()
    for route in routes:
        key = str(route)
        if key in seen:
            continue
        seen.add(key)
        unique.append(route)
    return unique


def _runs(pidfile: str, container=None) -> bool:
    """Whether a dhclient wrote this file. "dhclient -r" without one has nothing
    to end, and with -6 it took 5 seconds at each start of a client. It gives
    back only a lease that it finds in the file of leases, so say that too."""
    return _run_command(["test", "-s", pidfile], timeout=5, container=container).returncode == 0


def _run_command(cmd, timeout: int = 10, check: bool = False, container=None):
    """Run a subprocess command (optionally inside a container) and capture output.

    v0.5.241: container path now enforces `timeout`. Pre-fix, the
    subprocess.run branch below honored `timeout` but the
    container.exec_run branch had NO timeout enforcement at all —
    docker-py's exec_run blocks until the exec finishes, and a
    hanging dhclient/dnsmasq/pkill inside the container would
    freeze the entire request thread indefinitely. That's why
    `/api/device/remove` for a DHCP-mode device hung 90+ seconds
    on srv06 (2026-08-31), never got to the `device_db.remove_device`
    call, and the operator's UI kept showing the "removed" row
    because the DB row was never actually deleted.

    Root cause: dhclient's `-r` release attempts to send DHCPRELEASE.
    If the DHCP server is unreachable (never-leased stuck-in-
    Requesting client), dhclient can wait indefinitely for the ACK.

    Fix: run the exec in a thread and enforce the timeout on
    thread.join(). If the exec doesn't finish in time, return a
    non-zero "timed out" result and let the caller move on. The
    lingering exec inside the container still runs to completion
    on its own (docker-py leaks the API socket, but the container
    is usually being removed right after in the callers we care
    about — and even if it isn't, one leaked exec per timeout is
    a tiny cost compared to hanging the whole request forever).
    """
    cmd_display = cmd if isinstance(cmd, str) else " ".join(cmd)
    if container:
        logger.debug("[DHCP CMD][container %s] %s", container.name, cmd_display)
        exec_cmd = cmd if isinstance(cmd, (list, tuple)) else ["/bin/sh", "-c", cmd]
        _holder: Dict = {}

        def _do_exec():
            try:
                _holder["result"] = container.exec_run(
                    exec_cmd,
                    stdout=True,
                    stderr=True,
                    demux=True,
                )
            except Exception as _exc:
                _holder["exc"] = _exc

        _t = threading.Thread(target=_do_exec, name=f"dhcp-exec-{container.name}", daemon=True)
        _t.start()
        _t.join(timeout=max(1, int(timeout)))
        if _t.is_alive():
            logger.warning(
                "[DHCP CMD][container %s] TIMEOUT after %ds: %s "
                "(exec continues in background, thread abandoned)",
                container.name, timeout, cmd_display,
            )
            result = SimpleNamespace(
                returncode=124,  # Conventional shell "timed out" exit code.
                stdout="",
                stderr=f"docker exec timed out after {timeout}s",
            )
            if check:
                raise subprocess.TimeoutExpired(exec_cmd, timeout)
            return result
        if "exc" in _holder:
            raise _holder["exc"]
        exec_result = _holder["result"]
        stdout, stderr = exec_result.output if isinstance(exec_result.output, tuple) else (exec_result.output, b"")
        stdout = stdout.decode() if isinstance(stdout, (bytes, bytearray)) else (stdout or "")
        stderr = stderr.decode() if isinstance(stderr, (bytes, bytearray)) else (stderr or "")
        result = SimpleNamespace(returncode=exec_result.exit_code, stdout=stdout, stderr=stderr)
        if check and result.returncode != 0:
            raise subprocess.CalledProcessError(result.returncode, exec_cmd, stdout, stderr)
        return result
    else:
        logger.debug("[DHCP CMD] %s", cmd_display)
        cmd_args = cmd if isinstance(cmd, (list, tuple)) else cmd.split()
        return subprocess.run(
            cmd_args,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=check,
        )


def _parse_ipv4(interface: str, container=None) -> Optional[Dict[str, str]]:
    """Return IPv4 address/mask for interface if present."""
    try:
        result = _run_command(["ip", "-o", "-4", "addr", "show", "dev", interface], timeout=5, container=container)
        output = result.stdout.strip()
        if not output:
            return None
        parts = output.split()
        if "inet" in parts:
            idx = parts.index("inet")
            if idx + 1 < len(parts):
                cidr = parts[idx + 1]
                if "/" in cidr:
                    ip, mask = cidr.split("/", 1)
                    return {"ip": ip, "mask": mask}
    except Exception as exc:
        logger.debug("[DHCP] Failed to parse IPv4 for %s: %s", interface, exc)
    return None


def _parse_ipv6(interface: str, container=None) -> Optional[list]:
    """Return list of IPv6 address dictionaries present on the interface."""
    try:
        result = _run_command(
            ["ip", "-o", "-6", "addr", "show", "dev", interface],
            timeout=5,
            container=container,
        )
        output = result.stdout.strip()
        if not output:
            return None
        entries = []
        for line in output.splitlines():
            parts = line.split()
            if "inet6" not in parts:
                continue
            idx = parts.index("inet6")
            if idx + 1 >= len(parts):
                continue
            cidr = parts[idx + 1]
            if "/" not in cidr:
                continue
            ip, prefix = cidr.split("/", 1)
            entries.append({"ip": ip, "prefix": prefix})
        return entries or None
    except Exception as exc:
        logger.debug("[DHCP] Failed to parse IPv6 for %s: %s", interface, exc)
    return None


def _parse_gateway(interface: str, container=None, device_id: Optional[str] = None) -> Optional[str]:
    """Return default gateway for interface if present.

    Checks the main routing table first, then the device's VRF table
    (if the device has been provisioned into one). Without the VRF
    fallback, this would silently return None on any device whose
    dhclient-installed default route has already been migrated into
    the per-device VRF table (see _migrate_dhcp_route_to_vrf), even
    though the gateway is perfectly reachable through the VRF.
    """
    def _scan(extra_args):
        try:
            result = _run_command(
                ["ip", "route", "show"] + extra_args + ["dev", interface],
                timeout=5, container=container,
            )
            for line in result.stdout.splitlines():
                line = line.strip()
                if line.startswith("default via"):
                    parts = line.split()
                    if len(parts) >= 3:
                        return parts[2]
        except Exception as exc:
            logger.debug("[DHCP] route-show failed (%s): %s", " ".join(extra_args) or "main", exc)
        return None

    gw = _scan([])
    if gw:
        return gw

    # Fall back to the device's VRF table when available.
    if device_id:
        try:
            from utils.frr_docker import FRRDockerManager
            vrf_name = FRRDockerManager().vrf_name_for_device(device_id)
            if vrf_name:
                check = subprocess.run(
                    ["ip", "-o", "link", "show", vrf_name],
                    capture_output=True, text=True, timeout=5,
                )
                if check.returncode == 0 and (check.stdout or "").strip():
                    return _scan(["vrf", vrf_name])
        except Exception as exc:
            logger.debug("[DHCP] VRF gateway lookup failed for %s: %s", device_id, exc)
    return None


def _parse_gateway6(interface: str, container=None, device_id: Optional[str] = None) -> Optional[str]:
    """Return IPv6 default gateway for interface if present.

    Mirrors _parse_gateway shape (main table → device-VRF fallback)
    but reads `ip -6 route`. DHCPv6 leases don't always install a
    default route (SLAAC + RA handle that separately); when they
    don't, this returns None and callers should treat "no gateway"
    as informational, not an error.
    """
    def _scan(extra_args):
        try:
            result = _run_command(
                ["ip", "-6", "route", "show"] + extra_args + ["dev", interface],
                timeout=5, container=container,
            )
            for line in result.stdout.splitlines():
                line = line.strip()
                if line.startswith("default via"):
                    parts = line.split()
                    if len(parts) >= 3:
                        return parts[2]
        except Exception as exc:
            logger.debug("[DHCP] v6 route-show failed (%s): %s", " ".join(extra_args) or "main", exc)
        return None

    gw = _scan([])
    if gw:
        return gw

    if device_id:
        try:
            from utils.frr_docker import FRRDockerManager
            vrf_name = FRRDockerManager().vrf_name_for_device(device_id)
            if vrf_name:
                check = subprocess.run(
                    ["ip", "-o", "link", "show", vrf_name],
                    capture_output=True, text=True, timeout=5,
                )
                if check.returncode == 0 and (check.stdout or "").strip():
                    return _scan(["vrf", vrf_name])
        except Exception as exc:
            logger.debug("[DHCP] v6 VRF gateway lookup failed for %s: %s", device_id, exc)
    return None


def _pick_global_ipv6(addrs: Optional[list]) -> Optional[Dict[str, str]]:
    """From a _parse_ipv6 list, return the first non-link-local entry.

    _parse_ipv6 returns *every* inet6 on the interface — fe80::/10
    link-local, ULA, and any DHCPv6/SLAAC global address.
    The lease-display path wants the ONE global address that the
    server or SLAAC just handed out; link-local always exists and
    is meaningless to the operator.
    """
    if not addrs:
        return None
    for entry in addrs:
        ip = str(entry.get("ip") or "")
        if not ip:
            continue
        try:
            if ipaddress.IPv6Address(ip).is_link_local:
                continue
        except (ipaddress.AddressValueError, ValueError):
            continue
        return entry
    return None


def _migrate_dhcp_route_to_vrf(
    device_id: str,
    interface: str,
    gateway: str,
    family: str = "ipv4",
    container=None,
) -> bool:
    """Move dhclient's default route from main table → the device's VRF.

    Why this exists: dhclient runs in the host netns and doesn't know
    anything about Linux VRFs. When it gets a lease and installs the
    default route (`ip route add default via <gw> dev <iface>`), that
    route lands in the *main* routing table, even when <iface> is the
    slave of vrf-<device_id>. Sockets that bind to the VRF then look
    up routes in the VRF's table and find nothing → the device's
    container can't reach its gateway.

    This helper:
      1. Resolves the device's VRF name (only if one exists).
      2. Adds the default route to the VRF's table.
      3. Removes the duplicate from main.

    Best-effort — failures are logged at debug, not raised; legacy
    single-device deployments (no VRF) early-return harmlessly.
    """
    if not device_id or not interface or not gateway:
        return False
    try:
        from utils.frr_docker import FRRDockerManager
        vrf_name = FRRDockerManager().vrf_name_for_device(device_id)
        if not vrf_name:
            return False
        check = subprocess.run(
            ["ip", "-o", "link", "show", vrf_name],
            capture_output=True, text=True, timeout=5,
        )
        if check.returncode != 0 or not (check.stdout or "").strip():
            return False  # no VRF on this host
    except Exception as exc:
        logger.debug("[DHCP VRF] could not look up VRF for %s: %s", device_id, exc)
        return False

    ip_flag = "-6" if family == "ipv6" else "-4"
    # Add default to the VRF table (idempotent — `replace` instead of
    # `add` so a retry after partial success doesn't error).
    try:
        add_res = _run_command(
            ["ip", ip_flag, "route", "replace", "default",
             "via", gateway, "dev", interface, "vrf", vrf_name],
            timeout=5, container=container,
        )
        if add_res.returncode != 0:
            logger.warning(
                "[DHCP VRF] add default %s to vrf %s via %s failed: %s",
                family, vrf_name, gateway, (add_res.stderr or "").strip(),
            )
            return False
    except Exception as exc:
        logger.warning("[DHCP VRF] add-to-vrf raised for %s: %s", device_id, exc)
        return False

    # Remove the duplicate from main. Use the exact same shape so
    # iproute2 matches it. Best-effort — silent on absent.
    try:
        _run_command(
            ["ip", ip_flag, "route", "del", "default",
             "via", gateway, "dev", interface],
            timeout=5, container=container,
        )
    except Exception as exc:
        logger.debug("[DHCP VRF] main-table cleanup raised: %s", exc)

    logger.info(
        "[DHCP VRF] device %s: migrated default %s route via %s into %s",
        device_id, family, gateway, vrf_name,
    )
    return True


def move_late_default_route(device_id: str, interface: str) -> None:
    """Move the default route of a lease that came when start_dhcp_client no
    longer waited for it. dhclient put it into the server's own table, where
    it can take the server's answers away over the device's card."""
    from utils.dpdk_bind_safety import IF_INET6, collect_default_gateways
    from utils.frr_docker import is_in_table_of
    interface = _normalize_iface_name(interface)
    if not is_in_table_of(interface, device_id):
        return
    families = [("ipv4", "-4")]
    if os.path.exists(IF_INET6):
        families.append(("ipv6", "-6"))
    for family, flag in families:
        for gateway in collect_default_gateways(interface, flag):
            _migrate_dhcp_route_to_vrf(
                device_id, interface, gateway, family=family)


def _drop_unmarked_client_route(device_db, device_id: str, interface: str) -> None:
    """Take away the default route of a client that an older version started.

    It has no CLIENT_ROUTE_METRIC, so the server seems to be reached over it
    and nothing on this interface would be touched. The lease tells which
    route it is. It stays when it is the only way out."""
    from utils.dpdk_bind_safety import (
        SafetyCheckError, collect_default_gateways, collect_default_route_ifaces)
    from utils.frr_docker import is_in_table_of
    gateway = ((device_db.get_device(device_id) if device_db else None)
               or {}).get("dhcp_lease_gateway")
    if not gateway or is_in_table_of(interface, device_id):
        return
    try:
        over = set(collect_default_route_ifaces())
        if interface not in over or over == {interface} \
                or gateway not in collect_default_gateways(interface):
            return
        _run_command(["ip", "-4", "route", "del", "default",
                      "via", gateway, "dev", interface], timeout=5)
    except SafetyCheckError as exc:
        logger.warning("[DHCP] default route over %s not checked: %s",
                       interface, exc)


def _resolve_device_vrf(device_id: str) -> Optional[str]:
    """Return the VRF name for a device if one exists on the host.

    v0.5.218 (audit fix L): mirrors the VRF-lookup half of
    ``_migrate_dhcp_route_to_vrf`` so the server-mode route-install
    path can reuse it without pulling in the client-path migration
    logic. Returns None if no FRR manager is available, the device
    isn't wired to a VRF, or the VRF interface isn't present on the
    host (legacy single-device / no-VRF deployments).
    """
    if not device_id:
        return None
    try:
        from utils.frr_docker import FRRDockerManager
        vrf_name = FRRDockerManager().vrf_name_for_device(device_id)
        if not vrf_name:
            return None
        check = subprocess.run(
            ["ip", "-o", "link", "show", vrf_name],
            capture_output=True, text=True, timeout=5,
        )
        if check.returncode != 0 or not (check.stdout or "").strip():
            return None
        return vrf_name
    except Exception as exc:
        logger.debug(
            "[DHCP VRF] could not look up VRF for device %s: %s",
            device_id, exc,
        )
        return None


def _add_route_and_vrf_copy(
    net: str,
    *,
    gateway: str = "",
    interface: str = "",
    family: str = "ipv4",
    vrf_name: Optional[str] = None,
    container=None,
    log_prefix: str = "[DHCP]",
    label: str = "route",
) -> None:
    """Install a route into the main table, and mirror it into the
    device's VRF table when a VRF exists.

    v0.5.218 (audit fix L): the server-mode DHCP path used to only
    run ``ip route replace`` against host tables. When the DHCP
    server's interface is enslaved to a per-device VRF
    (``vrf-<device_id>``), routes in the main table are invisible to
    VRF-bound sockets and dnsmasq clients on the far side never see
    the return traffic. The client path handles this via
    ``_migrate_dhcp_route_to_vrf``; this helper is the server-path
    equivalent that gets called for each pool + gateway + static
    route so both the main table AND the VRF table hold the route.
    Legacy no-VRF deployments early-return harmlessly (vrf_name is
    None) and only the main-table route is installed — mirrors the
    pre-fix behaviour.
    """
    ip_flag = "-6" if family == "ipv6" else "-4"

    # v0.5.238: strip `via <gateway>` when the gateway is a LOCAL
    # IP on the target interface. Pre-fix, if the DHCP pool's
    # gateway == the server device's own interface IP (the common
    # case where the DHCP server IS the gateway for its clients),
    # `ip route add 172.16.30.0/24 via 172.16.30.1 dev vlan10`
    # was installed — asking the kernel to reach 172.16.30.x by
    # ARP'ing for its own IP 172.16.30.1, which gets its own MAC
    # back, and the packet loops. Symptom: server receives ICMP
    # echoes but can't reply (no packet leaves), and pinging OUT
    # from the server to a legit client fails too. Detect the
    # local-gateway case and emit a connected route (no `via`).
    _effective_gateway = gateway
    if gateway and interface and family == "ipv4":
        try:
            # v0.5.420 (audit stream-HH7): shlex.quote the interface
            # fragment so a DB row with shell metachars (`vlan10; rm
            # -rf /`) can't inject commands into `/bin/sh -c`.
            _probe = _run_command(
                ["/bin/sh", "-c",
                 f"ip -4 -o addr show dev {shlex.quote(str(interface))} 2>/dev/null | "
                 f"awk '{{for (i=1;i<=NF;i++) if ($i==\"inet\") "
                 f"print $(i+1)}}'"],
                container=container, timeout=5,
            )
            _own_ips = set()
            for _cidr in (_probe.stdout or "").split():
                _cidr = _cidr.strip()
                if "/" in _cidr:
                    _own_ips.add(_cidr.split("/", 1)[0])
            if gateway in _own_ips:
                logger.info(
                    "%s Route %s: gateway %s is a LOCAL IP on %s — "
                    "dropping `via %s` (connected-route only) so the "
                    "kernel doesn't ARP-loop.",
                    log_prefix, str(net), gateway, interface, gateway,
                )
                _effective_gateway = ""
        except Exception as _probe_exc:
            logger.debug(
                "%s local-gateway probe failed for %s on %s: %s",
                log_prefix, gateway, interface, _probe_exc,
            )

    # Main table (unchanged pre-fix behaviour) — BUT skip when the
    # interface is VRF-slaved.
    # v0.5.282 (ARP-J2): pre-fix wrote to BOTH the default main
    # table AND the VRF's table unconditionally. For a VRF-slaved
    # interface (`vlan10 master vrf-XXX`), the main-table copy is
    # dead weight: no packet in the default netns will ever match
    # `dev vlan10` route because vlan10 is enslaved. Worse, the
    # operator sees these useless routes in `ip route` and it
    # obscures the actual routing state. Only write the main-table
    # copy when there's NO vrf_name — that's the untagged /
    # legacy path where main-table IS the routing table used.
    if not vrf_name:
        try:
            cmd = ["ip", ip_flag, "route", "replace", str(net)]
            if _effective_gateway:
                cmd.extend(["via", _effective_gateway])
            if interface:
                cmd.extend(["dev", interface])
            _run_command(cmd, timeout=5, container=container)
            logger.info(
                "%s Added %s %s%s%s",
                log_prefix, label, str(net),
                f" via {_effective_gateway}" if _effective_gateway else "",
                f" dev {interface}" if interface else "",
            )
        except Exception as route_exc:
            logger.warning(
                "%s Failed to add %s %s: %s",
                log_prefix, label, str(net), route_exc,
            )

    # VRF-scoped mirror (v0.5.218) — only when the device sits in a VRF.
    if not vrf_name:
        return
    try:
        vrf_cmd = ["ip", ip_flag, "route", "replace", str(net)]
        # v0.5.238: same local-gateway strip as the main-table
        # branch above — the ARP-loop issue applies inside the VRF
        # too (the VRF's routing table also lists 172.16.30.1 as
        # local via the VRF's connected route on vlan10).
        if _effective_gateway:
            vrf_cmd.extend(["via", _effective_gateway])
        if interface:
            vrf_cmd.extend(["dev", interface])
        vrf_cmd.extend(["vrf", vrf_name])
        _run_command(vrf_cmd, timeout=5, container=container)
        logger.info(
            "%s Added %s %s in vrf %s%s%s",
            log_prefix, label, str(net), vrf_name,
            f" via {_effective_gateway}" if _effective_gateway else "",
            f" dev {interface}" if interface else "",
        )
    except Exception as vrf_exc:
        logger.warning(
            "%s Failed to add %s %s to vrf %s: %s",
            log_prefix, label, str(net), vrf_name, vrf_exc,
        )


def _remove_route_and_vrf_copy(
    net: str,
    *,
    gateway: str = "",
    interface: str = "",
    family: str = "ipv4",
    vrf_name: Optional[str] = None,
    container=None,
    log_prefix: str = "[DHCP]",
    label: str = "route",
) -> List[str]:
    """Remove a route from the main table AND the device's VRF mirror.

    v0.5.219 (audit fix C1): the v0.5.218 ``_add_route_and_vrf_copy``
    installed every server-mode DHCP route into BOTH the main table
    and the per-device VRF table. ``stop_dhcp_server`` was only
    calling ``ip route del`` against the main table — so on device
    Remove or Stop-then-Start with a different pool, the VRF-side
    copy of the old subnet stayed behind and dnsmasq clients on the
    far side kept seeing return traffic land on the wrong VRF next.

    This helper is the removal counterpart to
    ``_add_route_and_vrf_copy``: it issues ``ip route del`` in both
    the ``<net>`` and ``<net> via <gw>`` forms against the main
    table (mirroring the two shapes that stop_dhcp_server had to
    try pre-fix, because the add path uses either form depending on
    whether a gateway was supplied), then mirrors the same delete
    into the VRF table when one exists. Legacy no-VRF deployments
    pass vrf_name=None and only the main-table cleanup runs, so
    behaviour is identical to pre-fix for them.

    Returns a list of human-readable failure strings (one per
    subcommand whose exception was not "no such route"). Callers
    that thread failure info back to the operator (via
    ``stop_dhcp_server``'s ``failures`` accumulator) can append
    directly.
    """
    ip_flag = "-6" if family == "ipv6" else "-4"
    failures: List[str] = []

    def _try_del(cmd_extra):
        cmd = ["ip", ip_flag, "route", "del", str(net)] + cmd_extra
        try:
            _run_command(cmd, timeout=5, container=container)
        except Exception as exc:
            # Bubble up so the caller can decide — but only the
            # "with gateway" try-then-fall-back-to-bare path treats
            # a failure as fatal; the bare form is the safety net.
            raise exc

    # Main table — v0.5.420 (audit stream-HH1): mirror the install-
    # path guard. v0.5.282 made `_add_route_and_vrf_copy` SKIP the
    # main-table install whenever `vrf_name` is set (VRF-slaved
    # interfaces don't need a main-table copy). Pre-fix this
    # function kept doing the main-table del + fallbacks + `dev
    # iface` form unconditionally — all three fail with "No such
    # process" for a route that was never installed there, the
    # final failure appends to `failures`, and `stop_dhcp_server`
    # writes that string to `dhcp_last_error`. Every clean stop of
    # a VRF-slaved DHCP-server device reported spurious errors in
    # the UI's Last-Error column. Only attempt the main-table del
    # when the install path actually touches the main table.
    if not vrf_name:
        if gateway:
            try:
                _try_del(["via", gateway])
                logger.info(
                    "%s Removed %s %s via %s",
                    log_prefix, label, str(net), gateway,
                )
            except Exception as exc:
                # Silently fall through — bare form below.
                logger.debug(
                    "%s Failed to remove %s %s via %s (falling through): %s",
                    log_prefix, label, str(net), gateway, exc,
                )
        try:
            _try_del([])
            logger.info(
                "%s Removed %s %s (bare)", log_prefix, label, str(net),
            )
        except Exception as exc:
            # Try the `dev <iface>` form as a last resort — mirrors
            # the pre-fix "alternative route deletion" fallback that
            # stop_dhcp_server did for routes created with dev
            # interface.
            removed_with_dev = False
            if interface:
                try:
                    _try_del(["dev", interface])
                    logger.info(
                        "%s Removed %s %s dev %s",
                        log_prefix, label, str(net), interface,
                    )
                    removed_with_dev = True
                except Exception as dev_exc:
                    logger.debug(
                        "%s Also failed with dev %s: %s",
                        log_prefix, str(net), interface, dev_exc,
                    )
            if not removed_with_dev:
                logger.warning(
                    "%s Failed to remove %s %s: %s",
                    log_prefix, label, str(net), exc,
                )
                failures.append(f"remove {family} {label} {net}: {exc}")

    # VRF-scoped mirror (v0.5.219) — only when the device sits in a VRF.
    if not vrf_name:
        return failures

    def _try_del_vrf(cmd_extra):
        cmd = ["ip", ip_flag, "route", "del", str(net)] + cmd_extra + ["vrf", vrf_name]
        try:
            _run_command(cmd, timeout=5, container=container)
        except Exception as exc:
            raise exc

    if gateway:
        try:
            _try_del_vrf(["via", gateway])
            logger.info(
                "%s Removed %s %s via %s from vrf %s",
                log_prefix, label, str(net), gateway, vrf_name,
            )
        except Exception as exc:
            logger.debug(
                "%s Failed to remove %s %s via %s from vrf %s (falling through): %s",
                log_prefix, label, str(net), gateway, vrf_name, exc,
            )
    try:
        _try_del_vrf([])
        logger.info(
            "%s Removed %s %s from vrf %s",
            log_prefix, label, str(net), vrf_name,
        )
    except Exception as exc:
        removed_with_dev = False
        if interface:
            try:
                _try_del_vrf(["dev", interface])
                logger.info(
                    "%s Removed %s %s dev %s from vrf %s",
                    log_prefix, label, str(net), interface, vrf_name,
                )
                removed_with_dev = True
            except Exception as dev_exc:
                logger.debug(
                    "%s Also failed with dev %s in vrf %s: %s",
                    log_prefix, str(net), interface, vrf_name, dev_exc,
                )
        if not removed_with_dev:
            logger.warning(
                "%s Failed to remove %s %s from vrf %s: %s",
                log_prefix, label, str(net), vrf_name, exc,
            )
            failures.append(
                f"remove {family} {label} {net} vrf {vrf_name}: {exc}"
            )

    return failures


def _iface_has_ipv4_in_subnet(interface: str, subnet, container=None) -> bool:
    """True when `interface` has any IPv4 address that falls inside `subnet`."""
    try:
        result = _run_command(
            ["ip", "-o", "-4", "addr", "show", "dev", interface],
            timeout=5, container=container,
        )
        if result.returncode != 0:
            return False
        for line in (result.stdout or "").splitlines():
            parts = line.split()
            if "inet" not in parts:
                continue
            idx = parts.index("inet")
            if idx + 1 >= len(parts):
                continue
            cidr = parts[idx + 1]
            try:
                addr = ipaddress.IPv4Interface(cidr)
                if addr.ip in ipaddress.IPv4Network(subnet, strict=False):
                    return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def _own_network_of_pool(interface: str, pool_start: str, pool_end: str, container=None):
    """The network of an address of the interface that has the whole pool in
    it: 192.0.2.0/24 for the pool .50 to .60 on 192.0.2.1/24."""
    try:
        start, end = ipaddress.IPv4Address(pool_start), ipaddress.IPv4Address(pool_end)
        for ip, prefix in _iface_ipv4_addresses(interface, container=container):
            network = ipaddress.IPv4Network(f"{ip}/{prefix}", strict=False)
            if start in network and end in network:
                return network
    except Exception as exc:
        logger.debug("[DHCP] networks of %s not read: %s", interface, exc)
    return None


def _own_netmask_of_pool(interface: str, pool_start: str, pool_end: str, container=None) -> str:
    """The mask that the clients of this pool get, "" when the interface is not
    in its network (behind a relay). With the /28 around a small pool a client
    did not reach the rest of its network, nor its gateway."""
    network = _own_network_of_pool(interface, pool_start, pool_end, container=container)
    return str(network.netmask) if network else ""


def _ensure_ipv4_address(
    interface: str,
    pool_start: str,
    pool_end: str,
    gateway: str = "",
    ipv4_mask: str = "",
    container=None,
    relay_return_hop: str = "",
) -> Optional[str]:
    """Ensure the interface has an IPv4 address in the pool's subnet.

    v0.5.222: pre-fix ``start_dhcp_server`` had ``_ensure_ipv6_address``
    for the v6 side but nothing for v4. If the VLAN interface had no
    IPv4 in the pool's subnet, dnsmasq's launch failed with "no
    interface with matching address" and the operator saw
    ``dhcp_state="Failed"`` with the actual error hidden in server
    logs. Root cause on operator's srv06 setup: DHCP-server device
    added with pool ``192.168.30.10-192.168.30.200`` but no
    ``IPv4`` field set on the device (only the gateway subnet was
    known implicitly via the pool), so ``vlan200`` came up bare.

    Logic:
    - Prefer ``gateway`` when the operator provided one and it falls
      inside the pool subnet — that's the dnsmasq default GW anyway.
    - Otherwise, derive a ``.1`` in the pool's subnet. Not the pool
      range itself (want to leave that free for clients).
    - Skip if the interface already has an IPv4 in the pool subnet
      (idempotent).

    v0.5.245 (audit U relay-mode): SKIP anchor entirely when the
    caller supplied ``relay_return_hop`` — that field is the
    operator's declaration that the pool is served via a DHCP
    relay and the pool subnet does NOT live on the server's
    interface. Anchoring `.1` in a relayed pool causes the SERVER
    to claim the relay's IP (e.g. 192.168.30.1 = the switch's
    irb.30) and short-circuit dnsmasq's OFFER (kernel sees the
    OFFER's destination as its own IP → loopback, never leaves).
    Operator hit this exact case on srv06 2026-09-02: netgen
    stole the switch's 192.168.30.1 and DHCPOFFERs never reached
    the relay.

    Returns the IPv4 address assigned (or the pre-existing one), or
    None if the caller must fail loudly. Callers should surface the
    None case into ``dhcp_last_error`` so operators see it.
    """
    if not interface or not pool_start or not pool_end:
        return None
    if relay_return_hop:
        # v0.5.245: relay mode — do NOT anchor. The pool subnet is
        # remote (behind the relay). The server routes to it via
        # `relay_return_hop`; _add_route_and_vrf_copy installs
        # that route separately.
        logger.info(
            "[DHCP] Skipping IPv4 anchor on %s for pool %s-%s "
            "because relay_return_hop=%s (pool served via relay).",
            interface, pool_start, pool_end, relay_return_hop,
        )
        return None
    try:
        # Find the SUPERNET (smallest prefix that covers both
        # pool_start and pool_end in one contiguous block).
        # ``summarize_address_range`` returns the minimal set of
        # exact fragments — for 192.168.30.10-200 that's a bunch
        # of /27/28/29 pieces, and .1 wouldn't be inside any of
        # them. What we actually want is the classful/CIDR
        # supernet the operator implicitly means (a /24 for a
        # typical .10-.200 pool). Walk prefix lengths from /32
        # down to /8 and take the first one where both endpoints
        # land in the same subnet.
        start = ipaddress.IPv4Address(pool_start)
        end = ipaddress.IPv4Address(pool_end)
        if ipv4_mask:
            pool_network = ipaddress.IPv4Network(
                f"{pool_start}/{int(ipv4_mask)}", strict=False,
            )
            if end not in pool_network:
                # Operator's mask doesn't actually cover the pool
                # end; fall through to auto-derive so we don't
                # anchor to a bogus subnet.
                pool_network = None
        else:
            pool_network = None
        if pool_network is None:
            pool_network = None
            for prefixlen in range(32, 7, -1):
                candidate = ipaddress.IPv4Network(
                    f"{pool_start}/{prefixlen}", strict=False,
                )
                if end in candidate:
                    pool_network = candidate
                    break
            if pool_network is None:
                return None
    except Exception as exc:
        logger.warning("[DHCP] Cannot derive subnet from pool %s-%s: %s",
                       pool_start, pool_end, exc)
        return None

    # Already have a usable IPv4? Idempotent.
    # v0.5.432: one whose own network has the pool in it is usable too. The
    # pool .50 to .60 is the /28 above .48, so 192.0.2.1/24 did not count,
    # and the interface got 192.0.2.49/24 as a second address.
    if _iface_has_ipv4_in_subnet(interface, pool_network, container=container) or (
            _own_network_of_pool(interface, pool_start, pool_end, container=container)):
        logger.debug("[DHCP] Interface %s already has IPv4 in %s", interface, pool_network)
        return None

    # Pick an address: first usable host in the pool subnet that is
    # NOT the gateway.
    #
    # v0.5.287 (audit anchor-gateway-collision): pre-fix, when the
    # operator's declared gateway landed inside pool_network the
    # code EXPLICITLY set `server_ip = gateway`. That made netgen
    # claim the gateway's IP — for a lab where the gateway is an
    # external switch (`gateway = 172.16.30.1` = switch's irb.10),
    # netgen ended up owning the switch's IP on its own NIC. The
    # kernel then routed ARP replies for sibling anchors (e.g.
    # 172.16.30.2 on vlan10) via the parent NIC's connected route
    # OUT UNTAGGED — the switch's trunk port for VID 10 dropped
    # them as untagged garbage and ping-to-anchor failed silently
    # for the entire lifecycle of the device.
    #
    # v0.5.245 fixed this for relay-mode by skipping anchor
    # entirely. This fix extends the same principle to non-relay:
    # the gateway is BY DEFINITION external (the DHCP-offered
    # next-hop for clients), so netgen must never claim it.
    #
    # New logic: iterate hosts() and take the first one that isn't
    # the gateway. Preserves .1-first preference in the common case
    # (gateway not in pool) and correctly picks .2 when gateway=.1.
    server_ip = ""
    gw_addr = None
    if gateway:
        try:
            gw_addr = ipaddress.IPv4Address(gateway)
        except Exception:
            gw_addr = None
    # v0.5.230 (audit P server-9): pool_network.hosts() is empty
    # on /31 (RFC 3021 point-to-point, 0 usable hosts by the
    # default iterator) and /32 (single host, iterator returns
    # nothing). Pre-fix, `list(...)[0]` raised IndexError which
    # got swallowed by the bare `except Exception: return None`
    # so the operator saw no last_error explaining WHY the
    # server couldn't derive an IP. Fall through to using the
    # first address of the network (or the network address on
    # /32) explicitly, and if the pool truly is that small
    # return None with a clear log line — the caller writes it
    # to dhcp_last_error via _handle_start_failure.
    try:
        hosts_iter = list(pool_network.hosts())
        if hosts_iter:
            # v0.5.287: skip the gateway if it's inside the pool.
            for _h in hosts_iter:
                if gw_addr is None or _h != gw_addr:
                    server_ip = str(_h)
                    break
            if not server_ip:
                # Every host in the pool equals the gateway —
                # only possible with a truly degenerate /32 pool
                # whose sole host IS the gateway. Nothing left
                # to anchor; caller must surface this.
                logger.warning(
                    "[DHCP] Pool network %s has no non-gateway host "
                    "for the server IP (every candidate equals "
                    "gateway=%s).",
                    pool_network, gateway,
                )
                return None
        elif pool_network.prefixlen == 32:
            # /32 = pool of exactly one host; use it (only if
            # not the gateway).
            _sole = pool_network.network_address
            if gw_addr is not None and _sole == gw_addr:
                logger.warning(
                    "[DHCP] /32 pool %s IS the gateway %s — "
                    "cannot anchor server IP.",
                    pool_network, gateway,
                )
                return None
            server_ip = str(_sole)
        elif pool_network.prefixlen == 31:
            # /31 = two hosts; hosts() returns [] but both
            # addresses are valid endpoints. Pick the non-gateway
            # endpoint.
            _a = pool_network.network_address
            _b = pool_network.broadcast_address
            if gw_addr is not None and _a == gw_addr:
                server_ip = str(_b)
            elif gw_addr is not None and _b == gw_addr:
                server_ip = str(_a)
            else:
                server_ip = str(_a)
        else:
            logger.warning(
                "[DHCP] Pool network %s has no usable host for the "
                "server IP — pool is too small (prefix=%d).",
                pool_network, pool_network.prefixlen,
            )
            return None
    except Exception as exc:
        logger.warning(
            "[DHCP] Could not derive server IP from pool %s: %s",
            pool_network, exc,
        )
        return None

    # v0.5.236 (audit P3): honor the device's declared mask over
    # the pool-size derivation. Pre-fix, callers passed
    # ipv4_mask="" and mask_bits fell back to pool_network.prefixlen
    # (e.g. /29 for a narrow .100-.107 pool). Anchoring `.1/29` on
    # an interface the operator declared /24 makes off-pool hosts on
    # the /24 unreachable via the connected route. Prefer the mask
    # already on the interface if one is present.
    _existing_mask = ""
    if not ipv4_mask:
        try:
            # v0.5.420 (audit stream-HH7): shlex.quote the interface
            # fragment — defence-in-depth hygiene even though
            # `_normalize_iface_name` strips most hostile input.
            _probe = _run_command(
                ["/bin/sh", "-c",
                 f"ip -4 -o addr show dev {shlex.quote(str(interface))} 2>/dev/null | "
                 f"awk '{{for (i=1;i<=NF;i++) if ($i==\"inet\") print $(i+1)}}' | "
                 f"head -1"],
                container=container, timeout=5,
            )
            _existing_cidr = (_probe.stdout or "").strip()
            if "/" in _existing_cidr:
                _existing_mask = _existing_cidr.split("/", 1)[1].strip()
        except Exception:
            _existing_mask = ""
    mask_bits = ipv4_mask or _existing_mask or str(pool_network.prefixlen)

    # v0.5.290 (audit anchor-DAD): before we claim ``server_ip``,
    # probe the wire with arping -D to check if some other device
    # already owns it. v0.5.287 Fix A only skips the operator's
    # declared gateway; it can't know about IPs owned by external
    # devices whose addresses aren't in the DHCP-device config.
    # Common case that motivated this: pool 192.16.30.10-.200 with
    # gateway 172.16.30.1 (different subnet). Fix A derives
    # server_ip=192.16.30.1 as the first host — but the switch's
    # DHCP-relay agent already owns .1 on that subnet. Anchoring
    # it puts the switch's IP on netgen's own NIC → self-loop for
    # any relayed DHCP request → dnsmasq silently drops. Operator
    # on srv06 2026-09-11 hit this repeatedly; manual `ip addr
    # del` got undone by the next _ensure_ipv4_address call.
    #
    # DAD result → refuse-to-anchor path. If arping -D returns 1
    # (address in use by someone else), refuse and surface a clear
    # error message to dhcp_last_error via the caller so the
    # operator sees WHY the anchor didn't land (versus "no reason
    # given"). Idempotent behavior preserved for the case where
    # the IP is already OURS: _iface_has_ipv4_in_subnet at ~line
    # 1000 short-circuits before we get here.
    if _probe_ip_conflict(interface, server_ip, container=container):
        logger.warning(
            "[DHCP] Refusing to anchor %s on %s — DAD (arping -D) "
            "detected the address is already in use by another "
            "device on the segment. Likely the switch's own IP or "
            "another host in the same pool subnet. Set the DHCP "
            "device's gateway field to that IP so v0.5.287 Fix A "
            "skips it, or pick a different pool.",
            server_ip, interface,
        )
        return None

    try:
        result = _run_command(
            ["ip", "-4", "addr", "add", f"{server_ip}/{mask_bits}", "dev", interface],
            timeout=5, container=container,
        )
        _added_ok = (result.returncode == 0)
        stderr = (result.stderr or "").lower()
        _already_ok = ("file exists" in stderr or "already assigned" in stderr)
        if _added_ok:
            logger.info(
                "[DHCP] Assigned IPv4 %s/%s to %s for dnsmasq bind",
                server_ip, mask_bits, interface,
            )
            host_state.note_anchor(interface, f"{server_ip}/{mask_bits}")
        elif not _already_ok:
            logger.warning(
                "[DHCP] Failed to assign IPv4 %s/%s to %s: %s",
                server_ip, mask_bits, interface, result.stderr,
            )
            return None
        # From here on we know the IP is on the interface — either
        # we just added it OR it was there already. Fall through to
        # the v0.5.275 post-add plumbing.

        # v0.5.275 (DHCP-J2): verify the connected route landed in
        # the VRF's routing table. `ip addr add` on a VRF-slaved
        # interface SHOULD auto-install the connected route into
        # the enslaved table, but if the interface was moved into
        # the VRF AFTER an earlier `ip addr add` (or if the kernel
        # missed the trigger), the route can sit in the main table
        # 254 and nothing in the VRF has a path to the pool subnet.
        # Symptom the operator saw: netgen host cannot ping the
        # switch's gateway IP from inside the device's VRF because
        # there's no route to the pool subnet in that VRF's
        # table. Post-check + explicit install if missing.
        try:
            _vrf_name = _detect_iface_vrf(interface, container=container)
            if _vrf_name:
                _has = _vrf_has_connected_route(
                    _vrf_name, str(pool_network), interface,
                    container=container,
                )
                if not _has:
                    logger.info(
                        "[DHCP] VRF %s missing connected %s dev %s "
                        "(kernel auto-install didn't fire) — "
                        "installing explicitly",
                        _vrf_name, pool_network, interface,
                    )
                    _run_command(
                        [
                            "ip", "route", "add",
                            str(pool_network), "dev", interface,
                            "proto", "kernel", "scope", "link",
                            "src", server_ip, "vrf", _vrf_name,
                        ],
                        timeout=5, container=container,
                    )
        except Exception as _route_exc:
            logger.debug(
                "[DHCP] VRF connected-route post-check failed for "
                "%s on %s: %s",
                pool_network, interface, _route_exc,
            )

        # v0.5.282 (ARP-J1): verify the LOCAL-table entry landed in
        # the VRF's local table. `ip addr add X/N dev Y` on a
        # VRF-slaved Y SHOULD auto-install BOTH a main-table
        # connected route AND a `local X` entry in the VRF's
        # local table (255-in-VRF). The v0.5.275 (DHCP-J2) fix
        # covered the main-table path. But some kernel versions
        # (or timing races between interface enslavement and
        # `ip addr add`) skip the local-table entry — dst-is-
        # local check then fails for inbound frames to X and
        # the packet is silently dropped at rx. The operator's
        # exact symptom: switch pings anchor IP, ARP handshake
        # completes, but ICMP echo never gets a reply because the
        # kernel doesn't think X is one of its own addresses in
        # the VRF's context.
        # v0.5.286 (ARP-J6): fix broken v0.5.282 (ARP-J1) syntax.
        # The previous probe used `local/<ip>` as a route selector
        # which iproute2 doesn't understand → empty result → fell
        # through to the "install" branch. The install then used
        # BOTH `table local` AND `vrf <name>` which iproute2 rejects
        # as mutually exclusive selectors → silent error → local
        # entry never installed. So my whole ARP-J1 has been a no-op
        # since v0.5.282. Sixteen ships on the wrong path.
        #
        # Corrected: probe via `ip route show table local` (global
        # local table 255 — VRF-slaved iface local entries actually
        # land here on modern kernels), grep for `local <ip> dev
        # <iface>`. Install via `ip route add local <ip>/32 dev
        # <iface> proto kernel scope host src <ip>` (no `table` or
        # `vrf` — kernel routes to the correct table via the dev
        # parameter). Uses check-then-add pattern; kernel's own
        # EEXIST would show up in stderr but we swallow via the
        # broader try/except so add-when-already-present is fine.
        try:
            _has_local = False
            try:
                _probe = _run_command(
                    ["ip", "route", "show", "table", "local"],
                    timeout=3, container=container,
                )
                _out = _probe.stdout or ""
                # Look for `local <ip> dev <iface> ` — the space
                # after iface avoids matching `vlan100 ` prefix as
                # `vlan10 `.
                _needle = f"local {server_ip} dev {interface} "
                _has_local = (_needle in _out
                              or _out.rstrip().endswith(f"local {server_ip} dev {interface}"))
            except Exception:
                _has_local = False
            if not _has_local:
                logger.info(
                    "[DHCP] table-local missing local %s dev %s "
                    "(kernel auto-install didn't fire) — "
                    "installing explicitly",
                    server_ip, interface,
                )
                _add = _run_command(
                    [
                        "ip", "route", "add",
                        "local", f"{server_ip}/32",
                        "dev", interface,
                        "proto", "kernel", "scope", "host",
                        "src", server_ip,
                    ],
                    timeout=5, container=container,
                )
                # Log the outcome so operators can grep for
                # success/EEXIST/permission-denied.
                if _add.returncode == 0:
                    logger.info(
                        "[DHCP] table-local: added local %s dev %s",
                        server_ip, interface,
                    )
                else:
                    _err = (_add.stderr or "").strip()
                    if "File exists" in _err or "RTNETLINK answers: File exists" in _err:
                        # Kernel auto-install DID fire; probe was
                        # wrong. Not a real failure.
                        logger.debug(
                            "[DHCP] table-local: local %s dev %s "
                            "already present (probe missed it)",
                            server_ip, interface,
                        )
                    else:
                        logger.warning(
                            "[DHCP] table-local install failed for "
                            "local %s dev %s: %s (rc=%s)",
                            server_ip, interface, _err, _add.returncode,
                        )
        except Exception as _local_exc:
            logger.debug(
                "[DHCP] table-local post-check failed for "
                "%s on %s: %s",
                server_ip, interface, _local_exc,
            )

        # v0.5.280 (DHCP-K1): set arp_ignore=0 + arp_announce=0 on
        # the anchor interface so ARP replies work for the pool
        # anchor IP even when it's a SECONDARY address on the
        # subif. Many hosts default to arp_ignore=1 (respond only
        # if target IP is on the receiving interface — fine for
        # secondaries) but srv06's setup showed arp_ignore taking
        # values that silently dropped replies for the pool's
        # secondary IP (172.16.30.2 on vlan10 whose PRIMARY is
        # 192.168.30.5/24). The switch's ARP request then went
        # unanswered, its MAC table stayed empty for the anchor,
        # and pings + reachability checks failed. Set both
        # explicitly on this iface so behaviour is deterministic
        # regardless of host defaults.
        for _k, _v in (("arp_ignore", "0"), ("arp_announce", "0")):
            try:
                _run_command(
                    ["sysctl", "-w", f"net.ipv4.conf.{interface}.{_k}={_v}"],
                    timeout=3, container=container,
                )
            except Exception as _sysctl_exc:
                logger.debug(
                    "[DHCP] sysctl net.ipv4.conf.%s.%s=%s failed: %s",
                    interface, _k, _v, _sysctl_exc,
                )

        # v0.5.275 (DHCP-J3): send a gratuitous ARP so upstream
        # switches learn our MAC on this port immediately. Without
        # this the switch's MAC table only populates when netgen
        # sends its first frame with this src IP — which may not
        # happen until the first DHCPOFFER, minutes after startup.
        # Meanwhile pings + reachability checks from the switch to
        # the anchor IP fail because the switch has nothing in its
        # MAC table for that VLAN and rate-limits ARP-flood
        # attempts. `arping -c 2 -A -w 3 -I <iface> <ip>` from
        # iputils sends two unsolicited ARPs (option -A) with
        # source == target IP.
        try:
            _run_command(
                ["arping", "-c", "2", "-A", "-w", "3", "-I", interface, server_ip],
                timeout=5, container=container,
            )
        except Exception as _arping_exc:
            logger.debug(
                "[DHCP] Gratuitous ARP for %s on %s skipped: %s "
                "(iputils-arping may not be installed)",
                server_ip, interface, _arping_exc,
            )

        # v0.5.280 (DHCP-K2): register the anchor for periodic
        # re-arp so the switch's MAC table doesn't age out. Switch
        # MAC-aging defaults are typically 300s; if netgen doesn't
        # emit anything from this src IP inside that window (DHCP
        # servers are quiet between clients), the switch drops the
        # entry, subsequent switch→netgen packets for the anchor
        # have nowhere to go, and pings fail. The periodic thread
        # runs `arping -A` every 60s so the switch keeps refreshing
        # its MAC learning.
        _register_anchor_arp_refresh(interface, server_ip)
        return server_ip
    except Exception as exc:
        logger.warning(
            "[DHCP] Exception assigning IPv4 %s/%s to %s: %s",
            server_ip, mask_bits, interface, exc,
        )
    return None


def _detect_iface_vrf(interface: str, container=None) -> Optional[str]:
    """Return the VRF name the interface is enslaved to, or None if
    it's in the default VRF / cannot be determined. Uses
    `ip -o link show <iface>` which prints `... master vrf-XXX ...`
    when the interface is VRF-slaved."""
    try:
        res = _run_command(
            ["ip", "-o", "link", "show", interface],
            timeout=3, container=container,
        )
        if res.returncode != 0:
            return None
        for tok in (res.stdout or "").split():
            if tok.startswith("vrf-") or tok == "vrf-default":
                return tok
        # Alternate format: `master <name>` where <name> starts with vrf-.
        parts = (res.stdout or "").split()
        for i, tok in enumerate(parts):
            if tok == "master" and i + 1 < len(parts):
                master = parts[i + 1]
                if master.startswith("vrf-"):
                    return master
    except Exception:
        pass
    return None


# v0.5.280 (DHCP-K2): periodic gratuitous-ARP registry.
#
# Switch MAC-tables age entries after 300s (Cisco/Junos default) of
# inactivity. When a DHCP server is quiet between clients, the switch
# drops the netgen host's MAC learned for the pool anchor IP →
# subsequent switch-side pings + reachability checks for the anchor
# fail because the switch has nowhere to forward them.
#
# _ensure_ipv4_address's v0.5.275 one-shot gratuitous ARP handles
# session-start; this registry handles the STEADY STATE. Every
# ANCHOR_ARP_REFRESH_INTERVAL seconds a single background thread
# walks the registry and re-emits `arping -A` for each entry. That
# refreshes the switch's MAC table and keeps the operator's
# reachability probes green.
#
# The thread is a singleton, started lazily on first
# `_register_anchor_arp_refresh` call, daemon so process exit kills
# it. On DHCP-server stop the anchor is unregistered so the thread
# stops re-arping addresses that no longer belong to us.

_ANCHOR_ARP_REFRESH: Dict[str, Tuple[str, str]] = {}
_ANCHOR_ARP_REFRESH_LOCK = threading.Lock()
_ANCHOR_ARP_THREAD: Optional[threading.Thread] = None
_ANCHOR_ARP_THREAD_LOCK = threading.Lock()
ANCHOR_ARP_REFRESH_INTERVAL = 60.0


def _register_anchor_arp_refresh(interface: str, server_ip: str) -> None:
    """Add (interface, server_ip) to the periodic re-arp registry,
    keyed by ``<interface>#<ip>``. Idempotent — re-registering the
    same pair replaces the entry rather than duplicating. Starts
    the singleton refresher thread on first use."""
    if not interface or not server_ip:
        return
    key = f"{interface}#{server_ip}"
    with _ANCHOR_ARP_REFRESH_LOCK:
        _ANCHOR_ARP_REFRESH[key] = (interface, server_ip)
    _ensure_anchor_arp_thread()


def _unregister_anchor_arp_refresh(interface: str, server_ip: str = "") -> int:
    """Remove entries for `interface` (and optionally the specific
    server_ip). Called from stop_dhcp_server so we don't keep
    re-arping addresses that no longer belong to any active
    session. Returns the count of entries removed."""
    if not interface:
        return 0
    removed = 0
    with _ANCHOR_ARP_REFRESH_LOCK:
        for key in list(_ANCHOR_ARP_REFRESH.keys()):
            _iface, _ip = _ANCHOR_ARP_REFRESH[key]
            if _iface != interface:
                continue
            if server_ip and _ip != server_ip:
                continue
            _ANCHOR_ARP_REFRESH.pop(key, None)
            removed += 1
    return removed


def _ensure_anchor_arp_thread() -> None:
    """Start the periodic re-arp thread if it isn't already
    running. Daemon so process exit kills it."""
    global _ANCHOR_ARP_THREAD
    with _ANCHOR_ARP_THREAD_LOCK:
        if _ANCHOR_ARP_THREAD is not None and _ANCHOR_ARP_THREAD.is_alive():
            return
        _ANCHOR_ARP_THREAD = threading.Thread(
            target=_anchor_arp_refresh_loop,
            name="dhcp-anchor-arp-refresh",
            daemon=True,
        )
        _ANCHOR_ARP_THREAD.start()


def _anchor_arp_refresh_loop() -> None:
    """Background loop: every ANCHOR_ARP_REFRESH_INTERVAL seconds,
    emit `arping -A` for each registered (interface, server_ip)
    pair. Failures are logged at DEBUG (may fire on transient link
    flaps) and don't stop the loop."""
    import time as _time
    while True:
        try:
            _time.sleep(ANCHOR_ARP_REFRESH_INTERVAL)
        except Exception:
            return
        with _ANCHOR_ARP_REFRESH_LOCK:
            entries = list(_ANCHOR_ARP_REFRESH.values())
        for interface, server_ip in entries:
            try:
                _run_command(
                    ["arping", "-c", "1", "-A", "-w", "2",
                     "-I", interface, server_ip],
                    timeout=4,
                )
            except Exception as _exc:
                logger.debug(
                    "[DHCP anchor-arp] refresh for %s on %s failed: %s",
                    server_ip, interface, _exc,
                )


def _vrf_has_connected_route(vrf_name: str, subnet: str,
                             interface: str,
                             container=None) -> bool:
    """Return True iff the VRF's routing table has a connected
    route to `subnet` via `interface`. v0.5.275 (DHCP-J2)."""
    try:
        res = _run_command(
            ["ip", "route", "show", subnet, "vrf", vrf_name],
            timeout=3, container=container,
        )
        if res.returncode != 0:
            return False
        # Kernel-emitted connected routes look like:
        #   192.168.30.0/24 dev vlan10 proto kernel scope link src ...
        # Match on both the subnet and the interface name.
        for line in (res.stdout or "").splitlines():
            if subnet in line and f"dev {interface}" in line:
                return True
    except Exception:
        pass
    return False


def _vrf_has_connected_route_v6(vrf_name: str, subnet: str,
                                interface: str,
                                container=None) -> bool:
    """v0.5.338 (audit dhcpv6-vrf-connected-route-check): IPv6
    mirror of v0.5.275's `_vrf_has_connected_route`. Same class of
    kernel race: an IPv6 address added to a VRF-slaved interface
    should auto-install a connected route in the VRF's routing
    table, but the kernel skips it on some race conditions
    (interface flap during enslavement, VRF just created, etc.).
    Symptom: dnsmasq bind succeeds but egress from the VRF fails
    because there's no route to the pool subnet.

    Returns True iff the VRF has a connected route to `subnet`
    via `interface`.
    """
    try:
        res = _run_command(
            ["ip", "-6", "route", "show", subnet, "vrf", vrf_name],
            timeout=3, container=container,
        )
        if res.returncode != 0:
            return False
        # Kernel-emitted v6 connected routes look like:
        #   2001:db8:20::/64 dev vlan20 proto kernel metric 256
        for line in (res.stdout or "").splitlines():
            if subnet in line and f"dev {interface}" in line:
                return True
    except Exception:
        pass
    return False


def _v6_has_local_host_route(address: str, container=None) -> bool:
    """v0.5.338 (audit dhcpv6-local-host-route-check): IPv6 mirror
    of v0.5.282/286's v4 local-table probe. When the kernel skips
    auto-installing `local <ip>/128 dev lo table local`, packets
    destined to the netgen server's own IPv6 get treated as martian
    (no local match → drop). Rare on modern kernels but silently
    lethal — the operator sees "server up" but every ping/DHCPv6
    reply gets dropped.

    Returns True iff table `local` has a host route to `address`.
    """
    if not address:
        return False
    try:
        res = _run_command(
            ["ip", "-6", "route", "show", "table", "local",
             f"{address}/128"],
            timeout=3, container=container,
        )
        if res.returncode != 0:
            return False
        for line in (res.stdout or "").splitlines():
            if address in line and "local" in line:
                return True
    except Exception:
        pass
    return False


def _ensure_ipv6_post_add_plumbing(
    interface: str, address: str, prefix: str, container=None,
) -> None:
    """v0.5.352 (audit dhcpv6-helper-post-add-plumbing): VRF connected-
    route + local-table install for a v6 anchor. Extracted out of
    `start_dhcp_server` (v0.5.338) so every caller of
    `_ensure_ipv6_address` — including `arp_monitor`'s anchor-replay
    at tick time — inherits the healing. Prior to this consolidation
    only the initial Apply ran the checks; a netgen-server restart
    that fell through to arp_monitor's `_replay_dhcp_anchor_setup`
    reattached the v6 address but left the VRF egress route and
    local-table entry missing whenever the kernel had skipped auto-
    install (rare but silently lethal — dnsmasq bind succeeded, all
    packets martian-dropped).

    Best-effort. Every step is guarded; a kernel EEXIST from the
    address-already-present path just falls through as a no-op.
    """
    if not interface or not address or prefix is None:
        return
    try:
        _pool_net_str = str(
            ipaddress.IPv6Network(
                f"{address}/{prefix}", strict=False,
            )
        )
    except (ipaddress.AddressValueError, ValueError):
        return

    # v0.5.352 (mirrors v0.5.275 v4): VRF connected-route heal.
    try:
        _vrf_v6 = _detect_iface_vrf(interface, container=container)
        if _vrf_v6:
            if not _vrf_has_connected_route_v6(
                _vrf_v6, _pool_net_str, interface, container=container,
            ):
                logger.info(
                    "[DHCP] v0.5.352 VRF %s missing v6 connected "
                    "%s dev %s (kernel auto-install didn't fire) — "
                    "installing explicitly",
                    _vrf_v6, _pool_net_str, interface,
                )
                _run_command(
                    [
                        "ip", "-6", "route", "add",
                        _pool_net_str, "dev", interface,
                        "proto", "kernel", "metric", "256",
                        "vrf", _vrf_v6,
                    ],
                    timeout=5, container=container,
                )
    except Exception as _v6_route_exc:
        logger.debug(
            "[DHCP] v0.5.352 v6 VRF-route post-check failed for "
            "%s on %s: %s",
            address, interface, _v6_route_exc,
        )

    # v0.5.352 (mirrors v0.5.282/286 v4): local-table host-route heal.
    try:
        if not _v6_has_local_host_route(address, container=container):
            logger.info(
                "[DHCP] v0.5.352 v6 local-table missing local %s "
                "(kernel didn't auto-install) — installing explicitly",
                address,
            )
            _run_command(
                [
                    "ip", "-6", "route", "add",
                    "local", f"{address}/128",
                    "dev", interface,
                    "table", "local",
                ],
                timeout=5, container=container,
            )
    except Exception as _v6_local_exc:
        logger.debug(
            "[DHCP] v0.5.352 v6 local-host-route post-check failed "
            "for %s: %s",
            address, _v6_local_exc,
        )


def _ensure_ipv6_address(interface: str, address: str, prefix: str, container=None) -> bool:
    """Ensure the interface has the specified IPv6 address configured."""
    if not interface or not address or prefix is None:
        return False
    existing = _parse_ipv6(interface, container=container) or []
    # v0.5.338 (audit dhcpv6-mask-reconcile): mirror v0.5.236's v4
    # mask reconcile. If the iface already has an IPv6 address whose
    # subnet CONTAINS `address`, prefer that address's prefix over
    # the caller-supplied one. Prevents anchoring `2001:db8::1/125`
    # on an iface the operator declared /64 (which would install a
    # too-narrow connected route and misroute off-pool hosts in the
    # /64). Rare on v6 (most operators stick with /64) but harmless
    # to guard.
    try:
        _target_addr = ipaddress.IPv6Address(address)
        for entry in existing:
            _e_ip = entry.get("ip") or ""
            _e_pfx = entry.get("prefix")
            if not _e_ip or _e_pfx in (None, ""):
                continue
            try:
                if ipaddress.IPv6Address(_e_ip).is_link_local:
                    continue
                _e_net = ipaddress.IPv6Network(
                    f"{_e_ip}/{_e_pfx}", strict=False,
                )
                if _target_addr in _e_net and str(_e_pfx) != str(prefix):
                    logger.info(
                        "[DHCP] v0.5.338 mask reconcile: iface %s "
                        "already carries %s/%s covering the anchor "
                        "%s — using operator's declared /%s instead "
                        "of caller-supplied /%s",
                        interface, _e_ip, _e_pfx, address, _e_pfx, prefix,
                    )
                    prefix = str(_e_pfx)
                    break
            except (ipaddress.AddressValueError, ValueError):
                continue
    except (ipaddress.AddressValueError, ValueError):
        pass
    for entry in existing:
        if entry.get("ip") == address and str(entry.get("prefix")) == str(prefix):
            # v0.5.352: even when the address is already present,
            # re-run the plumbing so a mid-life restart of netgen-
            # server (arp_monitor replay path) still heals a missing
            # VRF route or local-table entry.
            _ensure_ipv6_post_add_plumbing(
                interface, address, prefix, container=container,
            )
            return True
    try:
        result = _run_command(
            ["ip", "-6", "addr", "add", f"{address}/{prefix}", "dev", interface],
            timeout=5,
            container=container,
        )
        if result.returncode == 0:
            logger.info("[DHCP] Added IPv6 address %s/%s to %s", address, prefix, interface)
            # v0.5.352: mirror the v0.5.275 v4 post-add plumbing —
            # VRF connected-route + local-table host-route heal.
            _ensure_ipv6_post_add_plumbing(
                interface, address, prefix, container=container,
            )
            return True
        logger.warning(
            "[DHCP] Failed to add IPv6 address %s/%s to %s: %s",
            address,
            prefix,
            interface,
            result.stderr,
        )
    except Exception as exc:
        logger.warning(
            "[DHCP] Exception while adding IPv6 address %s/%s to %s: %s",
            address,
            prefix,
            interface,
            exc,
        )
    return False


def _v6_probe_conflict(interface: str, address: str, container=None) -> str:
    """v0.5.337 (audit dhcpv6-dad-before-anchor): probe whether
    <address> is already claimed on the L2 before we attach it to
    <interface>. Mirrors the v4-side `_probe_ip_conflict` (v0.5.290).

    Returns the conflicting node's identity (as a short string) on
    conflict, or an empty string on "clear to claim".

    Method: send an ICMPv6 Neighbor Solicitation for the target
    with source `::` (unspecified) — that's exactly how the kernel
    runs DAD. Any Neighbor Advertisement we hear back means the
    address is taken. Uses `ndisc6` (from the `ndisc6` package,
    already required by DHCPv6 client path) when available, else
    falls back to a `ping6 -c 1 -W 1` probe (weaker: relies on
    ICMP echo which some hosts drop, but a positive reply is still
    a definite conflict).

    Fully best-effort: any exception → "" (proceed with anchor).
    Loud failure is worse than a rare DAD race.
    """
    if not interface or not address:
        return ""
    # v0.5.432: the interface can have it already, from the device. It then
    # answered its own probe, and the server did not start.
    try:
        if str(ipaddress.IPv6Address(address)) in {
                one["ip"] for one in _parse_ipv6(interface, container=container) or []}:
            return ""
    except ValueError:
        pass
    try:
        _which = _run_command(
            ["which", "ndisc6"], timeout=3, container=container,
        )
        _have_ndisc6 = (_which.returncode == 0 and (_which.stdout or "").strip())
    except Exception:
        _have_ndisc6 = False

    if _have_ndisc6:
        try:
            _r = _run_command(
                [
                    "ndisc6",
                    "-1",       # single query
                    "-w", "500",  # 500ms wait
                    "-q",
                    address, interface,
                ],
                timeout=3, container=container,
            )
            if _r.returncode == 0 and (_r.stdout or "").strip():
                _mac = (_r.stdout or "").strip().split()[0]
                logger.warning(
                    "[DHCP] v0.5.337 DADv6 conflict: %s answered by %s "
                    "on %s (ndisc6)", address, _mac, interface,
                )
                return f"ndisc6 got NA from {_mac}"
        except Exception as _exc:
            logger.debug(
                "[DHCP] v0.5.337 ndisc6 probe raised for %s on %s: %s "
                "(non-fatal; treating as clear-to-claim)",
                address, interface, _exc,
            )

    # ping fallback — weaker, but a positive reply is definitive.
    try:
        _p = _run_command(
            ["ping", "-6", "-c", "1", "-W", "1", "-I", interface, address],
            timeout=3, container=container,
        )
        if _p.returncode == 0:
            logger.warning(
                "[DHCP] v0.5.337 DADv6 conflict: %s answered `ping -6` "
                "on %s — address already in use", address, interface,
            )
            return "ping -6 reply from claimant"
    except Exception as _exc:
        logger.debug(
            "[DHCP] v0.5.337 ping -6 probe raised for %s on %s: %s "
            "(non-fatal)", address, interface, _exc,
        )
    return ""


def _v6_dad_poll(
    interface: str, address: str, device_id: str, device_db=None,
    container=None, timeout_seconds: int = 3,
) -> bool:
    """v0.5.337: after `_ensure_ipv6_address` adds an address, poll
    the iface's `ip -6 addr show` output for the `dadfailed` flag.
    The kernel runs DAD asynchronously post-add, so a conflict shows
    up on the address for a second or two after we return from
    `ip -6 addr add`. If the address ends up dadfailed, remove it
    and surface via dhcp_last_error so the operator sees WHY the
    subsequent dnsmasq bind fails.

    Returns True on clean (address is in `tentative`-cleared state
    and NOT `dadfailed`), False on dadfailed.
    """
    if not interface or not address:
        return True
    _deadline = time.time() + max(1, timeout_seconds)
    while time.time() < _deadline:
        try:
            _r = _run_command(
                ["ip", "-6", "-o", "addr", "show", "dev", interface],
                timeout=3, container=container,
            )
            for _line in (_r.stdout or "").splitlines():
                _toks = _line.split()
                try:
                    _idx = _toks.index("inet6")
                except ValueError:
                    continue
                if _idx + 1 >= len(_toks):
                    continue
                _cidr = _toks[_idx + 1]
                if not _cidr.startswith(f"{address}/"):
                    continue
                _flags = _toks[_idx + 2:] if len(_toks) > _idx + 2 else []
                if "dadfailed" in _flags:
                    logger.warning(
                        "[DHCP] v0.5.337 DAD post-add: %s on %s "
                        "reports dadfailed — kernel detected the "
                        "address is already claimed elsewhere. "
                        "Removing so dnsmasq doesn't bind to a dead "
                        "address.", address, interface,
                    )
                    _remove_ipv6_address(
                        interface, address, "128", container=container,
                    )
                    if device_db and device_id:
                        _update_device_db(
                            device_db, device_id,
                            {
                                "dhcp_last_error": (
                                    f"IPv6 anchor {address} on "
                                    f"{interface} failed kernel DAD "
                                    f"(dadfailed) — address is "
                                    f"claimed on the wire. Fix pool "
                                    f"config."
                                ),
                                "last_dhcp_check": datetime.now(timezone.utc).isoformat(),
                            },
                        )
                    return False
                if "tentative" not in _flags:
                    # Address is bound and past DAD — clean.
                    return True
                # Still tentative — keep polling until deadline.
                break
        except Exception as _exc:
            logger.debug(
                "[DHCP] v0.5.337 DAD poll raised for %s on %s: %s",
                address, interface, _exc,
            )
        time.sleep(0.2)
    # Deadline reached with still-tentative — assume clean (best
    # effort). Kernel will still emit dadfailed later if truly a
    # conflict; dhcp_monitor will catch the resulting bind failure.
    return True


def _remove_ipv4_address(interface: str, address: str, prefix: str, container=None) -> None:
    """v0.5.235 (audit U1): mirror of _remove_ipv6_address. Called
    on stop_dhcp_server so the IPv4 anchor that _ensure_ipv4_address
    added at start doesn't leak. Pre-fix, every pool rotation
    accumulated another /24 on the interface — operator saw two,
    three, four stale IPs on vlan10 after a few attach/detach
    cycles.
    """
    if not interface or not address:
        return
    _pfx = str(prefix) if prefix is not None else "24"
    try:
        _run_command(
            ["ip", "-4", "addr", "del", f"{address}/{_pfx}", "dev", interface],
            timeout=5,
            container=container,
        )
        logger.info("[DHCP] Removed IPv4 address %s/%s from %s", address, _pfx, interface)
    except Exception as exc:
        # Match _remove_ipv6_address logging shape — warning level so
        # operators see the swallowed failure but the caller can
        # still ignore it (this helper returns None).
        logger.warning(
            "[DHCP] Failed to remove IPv4 address %s/%s from %s: %s",
            address, _pfx, interface, exc,
        )
    # v0.5.290 (audit anchor-DAD, part 2): also remove the local-
    # table entry that v0.5.286 (ARP-J6) explicitly added. `ip -4
    # addr del` auto-removes local routes the KERNEL installed,
    # but NOT explicit routes an application installed via
    # `ip route add local ...`. Operator on srv06 2026-09-11 hit
    # this exact tail: manually removed 192.16.30.1/24 from vlan10
    # to break a self-loop, but the ARP-J6 explicit local route
    # persisted. Kernel then continued to treat 192.16.30.1 as
    # netgen'''s own IP → dropped every incoming packet claiming
    # src=192.16.30.1 as martian/spoofed, and dnsmasq never saw
    # relayed DHCP requests from the switch.
    #
    # Explicit-remove mirrors ARP-J6'''s explicit-install. Same
    # syntax modulo the verb; ignore "No such process" (kernel
    # already GC'''d it in most cases) and any other transient
    # errors — best-effort cleanup.
    try:
        _lr = _run_command(
            [
                "ip", "route", "del",
                "local", f"{address}/32",
                "dev", interface,
                "table", "local",
            ],
            timeout=5, container=container,
        )
        _rc = getattr(_lr, "returncode", 0)
        if _rc == 0:
            logger.info(
                "[DHCP] Removed local-table entry for %s dev %s "
                "(v0.5.286 ARP-J6 install)",
                address, interface,
            )
        else:
            _err = (getattr(_lr, "stderr", "") or "").strip()
            if "No such process" in _err or "No such file" in _err:
                logger.debug(
                    "[DHCP] Local-table entry for %s dev %s already "
                    "absent (kernel GC'''d it) — nothing to do",
                    address, interface,
                )
            else:
                logger.debug(
                    "[DHCP] Local-table entry cleanup for %s dev %s "
                    "returned rc=%s stderr=%r",
                    address, interface, _rc, _err[:200],
                )
    except Exception as _lr_exc:
        logger.debug(
            "[DHCP] Local-table entry cleanup for %s dev %s "
            "raised: %s (non-fatal)",
            address, interface, _lr_exc,
        )


def _collect_ipv4_anchor_candidates(dhcp_cfg: Optional[Dict]) -> set:
    """v0.5.239 (audit U-teardown-2): return the set of `(ip, prefix)`
    tuples that _ensure_ipv4_address COULD have added on behalf of
    this DHCP config, across every metadata source we track. Used
    by stop_dhcp_server and by the /api/device/remove sweep so a
    cleared `pool_networks` list (a prior Detach) doesn't leak the
    anchor past device removal.

    Sources scanned:
    - ``dhcp_cfg["pool_networks"]`` — the primary source (already
      resolved to CIDR strings).
    - ``dhcp_cfg["additional_pools"]`` — for each pool's
      pool_start/pool_end, derive the supernet the same way
      _ensure_ipv4_address does (smallest prefix that spans both).
    - ``dhcp_cfg["pool_start"]/[pool_end]`` — the top-level primary
      pool (may be empty if the operator only used additional_pools).
    - ``dhcp_cfg["gateway"]`` — the operator may have picked a
      gateway outside .1 (e.g., .254); include a /24 candidate for
      it so we don't miss the anchor when gateway ≠ .1.

    Returns anchors as ``{(ip_str, prefix_len_str), ...}``.
    """
    if not dhcp_cfg:
        return set()
    anchors: set = set()

    def _add_from_network(net):
        try:
            if not isinstance(net, ipaddress.IPv4Network):
                return
            hosts = list(net.hosts())
            if not hosts:
                return
            anchors.add((str(hosts[0]), str(net.prefixlen)))
        except Exception:
            pass

    def _derive_supernet(pool_start, pool_end):
        try:
            start = ipaddress.IPv4Address(str(pool_start))
            end = ipaddress.IPv4Address(str(pool_end))
        except Exception:
            return None
        for prefixlen in range(32, 7, -1):
            candidate = ipaddress.IPv4Network(f"{start}/{prefixlen}", strict=False)
            if end in candidate:
                return candidate
        return None

    for net_str in (dhcp_cfg.get("pool_networks") or []):
        try:
            _add_from_network(ipaddress.ip_network(str(net_str), strict=False))
        except Exception:
            continue

    _primary_net = _derive_supernet(dhcp_cfg.get("pool_start"), dhcp_cfg.get("pool_end"))
    if _primary_net is not None:
        _add_from_network(_primary_net)

    for _pool in _normalize_additional_pools(dhcp_cfg.get("additional_pools")):
        _add_pool_net = _derive_supernet(_pool.get("pool_start"), _pool.get("pool_end"))
        if _add_pool_net is not None:
            _add_from_network(_add_pool_net)

    # gateway fallback: use its /24 supernet (matches
    # _ensure_ipv4_address's classful assumption).
    _gw = dhcp_cfg.get("gateway") or dhcp_cfg.get("server_interface_ip")
    if _gw:
        try:
            _gw_net = ipaddress.IPv4Network(f"{_gw}/24", strict=False)
            _add_from_network(_gw_net)
            # Also add the gateway itself as a candidate — the operator
            # may have picked a non-.1 gateway that _ensure_ipv4_address
            # honored via ``server_ip = gateway``.
            anchors.add((str(_gw), "24"))
        except Exception:
            pass

    return anchors


def _collect_ipv6_anchor_candidates(dhcp_cfg: Optional[Dict]) -> set:
    """v0.5.354 (audit dhcpv6-scanner-parity): v6 mirror of
    `_collect_ipv4_anchor_candidates`. Returns the set of
    ``{(ip_str, prefix_len_str), ...}`` tuples that
    `_ensure_ipv6_address` COULD have added on behalf of this DHCP
    config, across every v6 metadata source we track. Used by
    `arp_monitor._scan_parent_nic_drift_v6` (v0.5.354) to detect
    v6 pool-subnet anchors that landed on the parent NIC.

    Sources scanned (both key spellings; mirrors the v0.5.351
    stop_dhcp_server sweep):
    - ``ipv6_server_ip`` + ``ipv6_prefix`` — the operator-set
      anchor when explicit.
    - First host of ``ipv6_pool_start``/``ipv6_prefix`` — the
      v0.5.230 auto-derive.
    - First host of legacy ``pool6_start``/``prefix6``.
    - ``ipv6_gateway`` — operator may have declared a distinct v6
      gateway that `_ensure_ipv6_address` honored via
      `server_ip = gateway`. Included with its declared prefix so
      the parent-NIC scan matches.
    """
    if not dhcp_cfg:
        return set()
    anchors: set = set()

    def _add_first_host(pool_start_str, prefix_str):
        # v0.5.357 (audit v6-hosts-generator-explosion): NEVER call
        # `list(_net.hosts())` on a v6 network — for prefix <= 126
        # that materializes up to 2^N addresses (a /64 → 2^64-2
        # entries) and hangs process startup. Regressed srv06 on
        # v0.5.356 upgrade: `_scan_parent_nic_drift_v6` (v0.5.354)
        # calls this collector on startup for every running DHCP-
        # server device, and py-spy caught the main thread stuck
        # inside `hosts()` before Flask could bind :5050.
        # Fix: compute the first host directly:
        #   * prefix <= 126 → network_address + 1 (matches what
        #     `hosts()` yields as its first item — the Subnet-Router
        #     Anycast at network_address is excluded).
        #   * prefix 127 → network_address (both endpoints usable).
        #   * prefix 128 → the address itself.
        try:
            _net = ipaddress.IPv6Network(
                f"{pool_start_str}/{prefix_str}", strict=False,
            )
            if _net.prefixlen >= 128:
                _first = _net.network_address
            elif _net.prefixlen == 127:
                _first = _net.network_address
            else:
                _first = _net.network_address + 1
            anchors.add((str(_first), str(prefix_str)))
        except (ipaddress.AddressValueError, ValueError):
            pass

    _v6_ip = str(dhcp_cfg.get("ipv6_server_ip") or "").strip()
    _v6_pfx_top = str(dhcp_cfg.get("ipv6_prefix") or dhcp_cfg.get("prefix6") or "").strip()
    if _v6_ip and _v6_pfx_top:
        anchors.add((_v6_ip, _v6_pfx_top))

    for _start_key, _pfx_key in (
        ("ipv6_pool_start", "ipv6_prefix"),
        ("pool6_start", "prefix6"),
    ):
        _ps = str(dhcp_cfg.get(_start_key) or "").strip()
        _pp = str(dhcp_cfg.get(_pfx_key) or "").strip()
        if _ps and _pp:
            _add_first_host(_ps, _pp)

    _v6_gw = str(dhcp_cfg.get("ipv6_gateway") or "").strip()
    if _v6_gw and _v6_pfx_top:
        anchors.add((_v6_gw, _v6_pfx_top))

    return anchors


def _iface_ipv4_addresses(interface: str, container=None) -> List[tuple]:
    """v0.5.239: enumerate ``[(ip, prefix), ...]`` currently assigned
    to `interface` (IPv4 only). Used by the anchor sweep so we only
    ``ip addr del`` addresses that actually exist on the wire.
    """
    if not interface:
        return []
    try:
        # v0.5.420 (audit stream-HH7): shlex.quote the interface.
        _probe = _run_command(
            ["/bin/sh", "-c",
             f"ip -4 -o addr show dev {shlex.quote(str(interface))} 2>/dev/null | "
             f"awk '{{for (i=1;i<=NF;i++) if ($i==\"inet\") print $(i+1)}}'"],
            container=container, timeout=5,
        )
    except Exception:
        return []
    out = []
    for cidr in (getattr(_probe, "stdout", "") or "").split():
        if "/" not in cidr:
            continue
        ip, _, pfx = cidr.partition("/")
        if ip and pfx:
            out.append((ip, pfx))
    return out


def _iface_ipv6_addresses(interface: str, container=None) -> List[tuple]:
    """v0.5.354 (audit dhcpv6-scanner-parity): v6 mirror of
    `_iface_ipv4_addresses`. Enumerate ``[(ip, prefix), ...]``
    currently assigned to `interface` (IPv6 only). Excludes link-
    local (`fe80::/10`) — those are kernel-managed and never a
    DHCPv6 anchor; including them would false-positive every
    healthy interface in the parent-NIC drift scan.

    Used by `arp_monitor._scan_parent_nic_drift_v6` (v0.5.354).
    """
    if not interface:
        return []
    out = []
    for entry in (_parse_ipv6(interface, container=container) or []):
        _ip = entry.get("ip") or ""
        _pfx = entry.get("prefix")
        if not _ip or _pfx in (None, ""):
            continue
        try:
            if ipaddress.IPv6Address(_ip).is_link_local:
                continue
        except (ipaddress.AddressValueError, ValueError):
            continue
        out.append((_ip, str(_pfx)))
    return out


def _probe_ip_conflict_scapy(interface: str, ip: str) -> bool:
    """v0.5.291 (audit anchor-DAD, fallback): pure-Scapy DAD probe
    for use when ``iputils-arping`` isn't installed on the host.
    Scapy is a hard netgen dependency (requirements.txt) so this
    is always available.

    Sends an ARP request (who-has ``ip``) via layer-2 srp on
    ``interface``. If any reply arrives, ``ip`` is claimed by
    another device on the segment → return True (conflict).

    Import scapy lazily (module-level would add startup cost
    to every dhcp.py user).
    """
    try:
        # Import here — scapy is heavy at import time.
        from scapy.all import ARP, Ether, srp, conf
    except Exception:
        return False
    try:
        # Suppress scapy's stdout chatter during the probe.
        _orig_verb = conf.verb
        conf.verb = 0
        try:
            pkt = Ether(dst="ff:ff:ff:ff:ff:ff") / ARP(pdst=ip)
            ans, _ = srp(
                pkt, iface=interface, timeout=3, retry=1, verbose=False,
            )
        finally:
            conf.verb = _orig_verb
    except Exception as _exc:
        logger.debug(
            "[DHCP] Scapy DAD for %s on %s raised: %s "
            "(inconclusive, not blocking anchor)",
            ip, interface, _exc,
        )
        return False
    return len(ans) > 0


def _probe_ip_conflict(
    interface: str, ip: str, container=None,
) -> bool:
    """v0.5.290 (audit anchor-DAD): probe whether ``ip`` is already
    claimed by ANOTHER device on the wire reachable through
    ``interface``, before netgen anchors it.

    Uses ``arping -D`` (Duplicate Address Detection): sends 2 ARP
    probes with sender=0.0.0.0 target=<ip>, exits 0 if no reply,
    1 if someone replies (i.e. the address is in use), other on
    error (arping missing, iface down, permissions).

    Returns True iff a conflict was detected. Errors from the probe
    (arping missing, transient issues) return False so we don't
    block legitimate anchor operations on tooling gaps — the
    caller still proceeds and the existing "ip addr add" path will
    surface any real failure.

    Motivation — operator's srv06 setup 2026-09-11: switch owns
    ``192.16.30.1`` as its DHCP relay-agent IP for a vlan30
    client subnet. Netgen's DHCP-server device on vlan10 has
    pool=192.16.30.10-.200 and gateway=172.16.30.1 (on a
    different subnet, so v0.5.287 Fix A can't skip it as the
    pool's gateway). Fix A derives server_ip = 192.16.30.1 as
    the first host — colliding with the switch. Netgen anchors
    .1, kernel routes DHCP replies via netgen's own copy of .1
    → self-loop → dnsmasq sees packets from its own IP and
    silently drops them. Manual ``ip addr del`` on the host
    gets undone by every subsequent ``_ensure_ipv4_address``
    call. DAD is the general-case guard: don't claim IPs owned
    by other devices we can see on the L2 segment.
    """
    if not interface or not ip:
        return False
    # Try arping first (fastest, most authoritative).
    try:
        _probe = _run_command(
            [
                "arping", "-D",
                "-c", "2",
                "-w", "3",
                "-I", interface,
                ip,
            ],
            timeout=6, container=container,
        )
        _rc = getattr(_probe, "returncode", 0)
        _stderr = (getattr(_probe, "stderr", "") or "").lower()
        _arping_missing = (
            "command not found" in _stderr
            or "no such file" in _stderr
            or "not found" in _stderr
        )
        if not _arping_missing:
            if _rc == 1:
                logger.info(
                    "[DHCP] DAD: arping -D found %s in use on %s "
                    "(rc=1)", ip, interface,
                )
                return True
            if _rc == 0:
                return False
            # Other rc — inconclusive; fall through to scapy.
            logger.debug(
                "[DHCP] arping -D on %s for %s returned rc=%s; "
                "trying scapy DAD fallback",
                interface, ip, _rc,
            )
    except FileNotFoundError:
        # arping binary not on PATH.
        pass
    except Exception as _exc:
        logger.debug(
            "[DHCP] arping DAD raised (%s); trying scapy fallback",
            _exc,
        )
    # v0.5.291: fall back to scapy-based ARP probe. Works on
    # any host with scapy installed (netgen hard dep).
    _scapy_hit = _probe_ip_conflict_scapy(interface, ip)
    if _scapy_hit:
        logger.info(
            "[DHCP] DAD (scapy fallback): %s replied to ARP on "
            "%s — IP is claimed by another device",
            ip, interface,
        )
    return _scapy_hit



def _remove_matching_ipv4_anchors(
    interface: str, candidates: set, container=None,
) -> List[str]:
    """v0.5.239: remove each `(ip, prefix)` in `candidates` from
    `interface`, but only when the address actually exists on the
    interface's assigned list. Returns the list of anchors removed
    (for logging). The intersection gate keeps this safe against
    over-broad candidate sets — an anchor we didn't add on this
    interface stays untouched.
    """
    if not interface or not candidates:
        return []
    _current = {(ip, pfx) for ip, pfx in _iface_ipv4_addresses(interface, container=container)}
    if not _current:
        return []
    _removed: List[str] = []
    for anchor_ip, anchor_pfx in list(candidates):
        # v0.5.420 (audit stream-HH13): tighten the match to EXACT
        # `(ip, prefix)`. Pre-fix the fallback branch matched ip-only
        # across any prefix — so a candidate `(192.168.30.16, "28")`
        # (derived from a /28 fragment of a /24 pool) would match
        # an operator-installed `192.168.30.16/24` on the same
        # interface and silently delete it on DHCP server Stop. The
        # safer story: only touch what we actually added. If the
        # IP matches but the mask differs, log at WARN so the
        # operator sees the near-miss and can clean it up by hand
        # or widen the candidate derivation.
        _match = None
        if (anchor_ip, anchor_pfx) in _current:
            _match = (anchor_ip, anchor_pfx)
        else:
            for _cur_ip, _cur_pfx in _current:
                if _cur_ip == anchor_ip and _cur_pfx != anchor_pfx:
                    # v0.5.432: it is netgen's own, with the mask of
                    # another address of the interface.
                    if host_state.is_anchor(interface, f"{_cur_ip}/{_cur_pfx}"):
                        _match = (_cur_ip, _cur_pfx)
                        break
                    logger.warning(
                        "[DHCP] v0.5.420 HH13: anchor sweep for %s/%s "
                        "on %s found %s/%s with a DIFFERENT prefix; "
                        "NOT removing (pre-fix would have deleted it, "
                        "but it may be operator-installed and unrelated).",
                        anchor_ip, anchor_pfx, interface,
                        _cur_ip, _cur_pfx,
                    )
                    break
        if not _match:
            continue
        _remove_ipv4_address(interface, _match[0], _match[1], container=container)
        host_state.forget_anchor(interface, f"{_match[0]}/{_match[1]}")
        _removed.append(f"{_match[0]}/{_match[1]}")
    return _removed


def _remove_matching_ipv6_anchors(
    interface: str, candidates: set, container=None,
) -> List[str]:
    """v0.5.351 (audit stop-server-v6-anchor-sweep-missing): v6
    mirror of v0.5.239's `_remove_matching_ipv4_anchors`. Removes
    each `(ip, prefix)` in `candidates` from `interface`, but only
    when the address actually exists on the interface's current
    v6 assignment list. Pre-fix, `stop_dhcp_server` only removed
    the exact `ipv6_server_ip` — rotating a server's v6 pool
    (server_ip / prefix change) left the OLD /64 anchor stuck on
    the interface until the operator manually cleaned it.

    Returns the list of anchors actually removed (for logging).
    Empty candidates → no-op.
    """
    if not interface or not candidates:
        return []
    _current = set()
    for _entry in (_parse_ipv6(interface, container=container) or []):
        _ip = _entry.get("ip") or ""
        _pfx = _entry.get("prefix")
        if not _ip or _pfx in (None, ""):
            continue
        # Skip link-local — never a DHCPv6 anchor.
        try:
            if ipaddress.IPv6Address(_ip).is_link_local:
                continue
        except (ipaddress.AddressValueError, ValueError):
            continue
        _current.add((_ip, str(_pfx)))
    if not _current:
        return []
    _removed: List[str] = []
    for anchor_ip, anchor_pfx in list(candidates):
        _key = (str(anchor_ip), str(anchor_pfx))
        # Match either exact (ip,pfx) OR ip-only (mask may have
        # drifted from what the caller guessed).
        _match = None
        if _key in _current:
            _match = _key
        else:
            for _cur_ip, _cur_pfx in _current:
                if _cur_ip == str(anchor_ip):
                    _match = (_cur_ip, _cur_pfx)
                    break
        if not _match:
            continue
        _remove_ipv6_address(interface, _match[0], _match[1], container=container)
        _removed.append(f"{_match[0]}/{_match[1]}")
    return _removed


def _remove_ipv6_address(interface: str, address: str, prefix: str, container=None) -> None:
    """Remove an IPv6 address from an interface."""
    if not interface or not address or prefix is None:
        return
    try:
        _run_command(
            ["ip", "-6", "addr", "del", f"{address}/{prefix}", "dev", interface],
            timeout=5,
            container=container,
        )
        logger.info("[DHCP] Removed IPv6 address %s/%s from %s", address, prefix, interface)
    except Exception as exc:
        # v0.5.217 (audit fix D): upgrade debug->warning so operators
        # can see the swallowed failure in server logs. The caller
        # can still ignore it (this helper returns None), but the
        # trail is now visible.
        logger.warning(
            "[DHCP] Failed to remove IPv6 address %s/%s from %s: %s",
            address,
            prefix,
            interface,
            exc,
        )

    # v0.5.352 (audit dhcpv6-local-table-cleanup): mirror v0.5.290's
    # v4 local-table cleanup. `_ensure_ipv6_post_add_plumbing` (also
    # v0.5.352) installs `local <address>/128 dev <iface> table
    # local` after every anchor add. Without a paired remove here,
    # every anchor rotation leaves a v6 `/128` local ghost in table
    # local — a later address that lands anywhere else will match
    # this stale local entry and get martian-dropped. Kernel usually
    # GCs when the last iface reference goes away, but VRF-slaved
    # ifaces + secondary anchors defeat the GC. Explicit remove
    # mirrors the v0.5.290 v4 pattern verbatim.
    try:
        _lr = _run_command(
            [
                "ip", "-6", "route", "del",
                "local", f"{address}/128",
                "dev", interface,
                "table", "local",
            ],
            timeout=5, container=container,
        )
        _rc = getattr(_lr, "returncode", 0)
        if _rc == 0:
            logger.info(
                "[DHCP] v0.5.352 removed v6 local-table entry for "
                "%s dev %s",
                address, interface,
            )
        else:
            _err = (getattr(_lr, "stderr", "") or "").strip()
            if "No such process" in _err or "No such file" in _err:
                logger.debug(
                    "[DHCP] v0.5.352 v6 local-table entry for %s dev "
                    "%s already absent (kernel GC'd it)",
                    address, interface,
                )
            else:
                logger.debug(
                    "[DHCP] v0.5.352 v6 local-table cleanup for %s "
                    "dev %s returned rc=%s stderr=%r",
                    address, interface, _rc, _err[:200],
                )
    except Exception as _lr_exc:
        logger.debug(
            "[DHCP] v0.5.352 v6 local-table cleanup for %s dev %s "
            "raised: %s (non-fatal)",
            address, interface, _lr_exc,
        )


def _verify_interface_exists(interface: str, container=None) -> bool:
    """Verify that the interface exists in the container/host."""
    try:
        result = _run_command(["ip", "link", "show", interface], timeout=5, container=container)
        if result.returncode == 0 and interface in result.stdout:
            logger.debug("[DHCP] Interface %s exists", interface)
            return True
        logger.warning("[DHCP] Interface %s not found", interface)
        return False
    except Exception as exc:
        logger.warning("[DHCP] Failed to verify interface %s: %s", interface, exc)
        return False


def _kill_stale_dhclients(interface: str, container=None) -> int:
    """v0.5.240 (audit U client-restart): sweep every dhclient bound
    to `interface` and kill it. Complement to `dhclient -r -pf <pf>`
    release, which reads a SINGLE pidfile and only takes down that
    one dhclient. On a stale-pidfile / mismatched-pidfile-name /
    orphaned-process path, `-r` silently misses the old dhclient
    and the next Start spawns a SECOND concurrent dhclient. After
    a few Apply/Restart cycles the operator ends up with 3+
    dhclient processes fighting each other for the same interface,
    all in various backoff states — no lease ever settles because
    the daemons RELEASE each other's leases and the DHCP monitor
    sees "Requesting" forever.

    Observed on srv06 2026-08-31:
        68 dhclient -4 -nw -pf /run/dhclient-vlan30-ipv4.pid ... vlan30
        97482 dhclient -4 -nw -pf /run/dhclient-vlan30-ipv4.pid ... vlan30
        102165 dhclient -4 -nw -pf /run/dhclient-vlan30-ipv4.pid ... vlan30
    (three processes with the SAME pidfile — dhclient forks and the
    parent's pidfile only records the latest child.)

    Uses `_is_dhclient_running`'s same argv-token match logic — the
    interface name has to appear as a whole argv token (anchored
    via ``pgrep -a -f dhclient`` + Python-side split, exactly like
    v0.5.218 fix M), so `eth1` doesn't match `eth10`.

    Returns the count killed (for logging).
    """
    if not interface:
        return 0
    try:
        _probe = _run_command(
            ["pgrep", "-a", "-f", "dhclient"],
            timeout=5, container=container,
        )
    except Exception as exc:
        logger.debug("[DHCP] pgrep dhclient failed: %s", exc)
        return 0
    if _probe.returncode not in (0, 1):
        return 0
    _pids: List[str] = []
    for line in (_probe.stdout or "").splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) < 2:
            continue
        argv = parts[1].split()
        # Same guard as _is_dhclient_running: whole-token match
        # rules out prefix collisions (eth1 ≠ eth10).
        if interface in argv:
            _pids.append(parts[0])
    if not _pids:
        return 0
    logger.info(
        "[DHCP] Sweeping %d stray dhclient(s) on %s: pids=%s",
        len(_pids), interface, ",".join(_pids),
    )
    for _pid in _pids:
        try:
            _run_command(["kill", _pid], timeout=3, container=container)
        except Exception as exc:
            logger.debug("[DHCP] kill %s failed: %s", _pid, exc)
    # A brief settle so the next start's spawn doesn't race a still-
    # exiting parent — dhclient's argv-owning parent takes a moment
    # to reap after SIGTERM.
    time.sleep(0.3)
    # SIGKILL any survivor. dhclient normally exits on SIGTERM in
    # under 100ms; a leftover here means the process refused TERM.
    try:
        _probe2 = _run_command(
            ["pgrep", "-a", "-f", "dhclient"],
            timeout=5, container=container,
        )
        if _probe2.returncode == 0:
            for line in (_probe2.stdout or "").splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) < 2:
                    continue
                argv = parts[1].split()
                if interface in argv:
                    try:
                        _run_command(["kill", "-9", parts[0]], timeout=3, container=container)
                    except Exception:
                        pass
    except Exception:
        pass
    return len(_pids)


def _end_client_beside_frr(device_id: str, interface: str) -> None:
    """End a DHCP client that a version up to 0.5.431 left in the FRR container"""
    try:
        there = docker.from_env(timeout=30).containers.list(
            filters={"name": f"-frr-{device_id}"})
    except Exception as exc:
        logger.debug("[DHCP] FRR container of %s not looked at: %s", device_id, exc)
        return
    for container in there:
        _kill_stale_dhclients(interface, container=container)
        _kill_stale_dhcp6c(interface, container=container)


def _is_dhclient_running(interface: str, container=None) -> bool:
    """Check whether a dhclient process is running for the given interface.

    v0.5.218 (audit fix M): pre-fix used
    ``pgrep -f 'dhclient.*{interface}'`` — an unanchored substring
    match. That returned true for ``dhclient eth10`` when
    ``interface="eth1"``, producing a false-positive "running"
    reading that skewed ``needs_restart`` in the monitor. Fix:
    parse ``pgrep -a -f dhclient`` output ourselves and compare
    each row's argv against the interface name as an *exact*
    whitespace-separated token — no more prefix collisions.
    """
    if not interface:
        return False
    try:
        # -a prints "PID cmd argv..." per matching process.
        result = _run_command(
            ["pgrep", "-a", "-f", "dhclient"],
            timeout=5, container=container,
        )
        if result.returncode not in (0, 1):
            # pgrep returns 1 when there are no matches; anything
            # else is an unexpected error — fall through to False.
            return False
        for line in (result.stdout or "").splitlines():
            # Split off the leading PID, then match argv tokens.
            parts = line.strip().split(None, 1)
            if len(parts) < 2:
                continue
            argv = parts[1].split()
            # Only match if `interface` appears as a WHOLE token
            # in argv — this rules out ``eth1`` matching ``eth10``
            # and any file-path token that merely contains the name
            # as a substring.
            if interface in argv:
                return True
        return False
    except Exception as exc:
        logger.debug(
            "[DHCP] Failed to determine dhclient status for %s: %s",
            interface, exc,
        )
        return False


def _kill_stale_dhcp6c(interface: str, container=None) -> int:
    """v0.5.338 (audit dhcpv6-stragglers-sweep): dhcp6c counterpart
    of v0.5.240's `_kill_stale_dhclients`. Sweep every dhcp6c bound
    to `interface` and kill it before spawning a fresh one.

    Pre-fix, the v6 client path at `start_dhcp_client` did a bare
    `pkill -f "dhcp6c.*{interface}"` — the same UNANCHORED
    substring match that v0.5.218 fix M explicitly rejected for
    the v4 side: `vlan1` matches `vlan10`, so a dhcp6c bound to
    vlan10 gets killed when you meant to restart vlan1's. And a
    single pkill doesn't survive dhcp6c's fork-and-drop-parent
    pattern the way `_kill_stale_dhclients` does — orphaned dhcp6c
    processes accumulate across Restart cycles.

    Uses `_is_dhcp6c_running`'s whole-token argv match logic.
    Returns count killed for logging.
    """
    if not interface:
        return 0
    try:
        _probe = _run_command(
            ["pgrep", "-a", "-f", "dhcp6c"],
            timeout=5, container=container,
        )
    except Exception as exc:
        logger.debug("[DHCP] pgrep dhcp6c failed: %s", exc)
        return 0
    if _probe.returncode not in (0, 1):
        return 0
    _pids: List[str] = []
    for line in (_probe.stdout or "").splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) < 2:
            continue
        argv = parts[1].split()
        if interface in argv:
            _pids.append(parts[0])
    if not _pids:
        return 0
    logger.info(
        "[DHCP] v0.5.338 Sweeping %d stray dhcp6c(s) on %s: pids=%s",
        len(_pids), interface, ",".join(_pids),
    )
    for _pid in _pids:
        try:
            _run_command(["kill", _pid], timeout=3, container=container)
        except Exception as exc:
            logger.debug("[DHCP] kill %s failed: %s", _pid, exc)
    time.sleep(0.3)
    # SIGKILL survivors.
    try:
        _probe2 = _run_command(
            ["pgrep", "-a", "-f", "dhcp6c"],
            timeout=5, container=container,
        )
        if _probe2.returncode == 0:
            for line in (_probe2.stdout or "").splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) < 2:
                    continue
                argv = parts[1].split()
                if interface in argv:
                    try:
                        _run_command(
                            ["kill", "-9", parts[0]],
                            timeout=3, container=container,
                        )
                    except Exception:
                        pass
    except Exception:
        pass
    return len(_pids)


def _is_dhcp6c_running(interface: str, container=None) -> bool:
    """v0.5.337 (audit dhcpv6-monitor-in-flight-gate): dhcp6c
    counterpart of `_is_dhclient_running`. Used by the client-
    snapshot code to detect mid-SOLICIT v6 clients and by
    dhcp_monitor to gate its restart loop — without this, a
    v6-only client mid-SOLICIT looks like `dhcp_state="No Lease"`,
    monitor restarts it every poll, and SOLICIT never finishes.

    Uses whole-token argv match (same trick as v0.5.218 fix M for
    dhclient) so `vlan1` doesn't false-positive for `vlan10`.
    """
    if not interface:
        return False
    try:
        result = _run_command(
            ["pgrep", "-a", "-f", "dhcp6c"],
            timeout=5, container=container,
        )
        if result.returncode not in (0, 1):
            return False
        for line in (result.stdout or "").splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) < 2:
                continue
            argv = parts[1].split()
            if interface in argv:
                return True
        return False
    except Exception as exc:
        logger.debug(
            "[DHCP] Failed to determine dhcp6c status for %s: %s",
            interface, exc,
        )
        return False


def get_dhcp_client_snapshot(
    device_db,
    device_id: str,
    interface: str,
    dhcp_config: Optional[Dict] = None,
) -> Dict:
    """
    Retrieve the current DHCP client status for the specified device/interface without mutating state.
    """
    timestamp = datetime.now(timezone.utc).isoformat()
    snapshot = {
        "dhcp_mode": "client",
        "dhcp_state": "Stopped",
        "dhcp_running": False,
        "dhcp_lease_ip": "",
        "dhcp_lease_mask": "",
        "dhcp_lease_gateway": "",
        "dhcp_lease_server": "",
        "dhcp_lease_expires": None,
        "dhcp_lease_subnet": "",
        "ipv4_address": "",
        "ipv4_mask": "",
        "ipv4_gateway": "",
        # v0.5.302 (IPv6 DHCP client): mirror the IPv4 lease surface
        # so the UI can show the DHCPv6-leased address in the IPv6
        # column the same way v0.5.294-301 shows the v4 lease in
        # the IPv4 column. Empty until a global (non-link-local)
        # inet6 shows up on the interface.
        "dhcp_lease_ip6": "",
        "dhcp_lease_prefix6": "",
        "dhcp_lease_gateway6": "",
        "ipv6_address": "",
        "ipv6_mask": "",
        "ipv6_gateway": "",
        "last_dhcp_check": timestamp,
    }

    if not device_id or not interface:
        return snapshot

    container = _get_dhcp_container(device_id, mode="client")
    if not container:
        logger.debug("[DHCP] No DHCP client container found for %s", device_id)
        return snapshot

    try:
        container.reload()
    except Exception as exc:
        logger.debug("[DHCP] Failed to reload container for %s: %s", device_id, exc)

    if getattr(container, "status", None) != "running":
        logger.debug("[DHCP] DHCP client container %s not running", container.name)
        return snapshot

    ip_info = _parse_ipv4(interface, container=container)
    gateway = _parse_gateway(interface, container=container, device_id=device_id) or ""
    dhclient_running = _is_dhclient_running(interface, container=container)

    # v0.5.302: also probe IPv6 lease state.
    ip6_info = _pick_global_ipv6(_parse_ipv6(interface, container=container))
    gateway6 = _parse_gateway6(interface, container=container, device_id=device_id) or ""

    if ip_info:
        snapshot["dhcp_state"] = "Leased"
        snapshot["dhcp_running"] = True
        snapshot["dhcp_lease_ip"] = ip_info.get("ip", "")
        snapshot["dhcp_lease_mask"] = ip_info.get("mask", "")
        snapshot["dhcp_lease_gateway"] = gateway
        try:
            if snapshot["dhcp_lease_ip"] and snapshot["dhcp_lease_mask"]:
                snapshot["dhcp_lease_subnet"] = str(
                    ipaddress.IPv4Interface(f"{snapshot['dhcp_lease_ip']}/{snapshot['dhcp_lease_mask']}").network
                )
        except Exception as exc:
            logger.debug("[DHCP] Failed to derive subnet for %s: %s", interface, exc)
        snapshot["ipv4_address"] = (
            f"{snapshot['dhcp_lease_ip']}/{snapshot['dhcp_lease_mask']}"
            if snapshot["dhcp_lease_ip"] and snapshot["dhcp_lease_mask"]
            else snapshot["dhcp_lease_ip"]
        )
        snapshot["ipv4_mask"] = snapshot["dhcp_lease_mask"]
        snapshot["ipv4_gateway"] = gateway
    else:
        snapshot["dhcp_state"] = "Requesting" if dhclient_running else "No Lease"
        snapshot["dhcp_running"] = dhclient_running
        snapshot["dhcp_lease_gateway"] = gateway

    # v0.5.302 (IPv6 DHCP client): populate v6 lease surface
    # independently of the v4 state. A dual-stack client can be
    # v4-leased with v6 still requesting, or vice versa. If EITHER
    # family is leased, flip dhcp_state to "Leased" so the row
    # isn't shown as "No Lease" while v6 is up.
    if ip6_info:
        snapshot["dhcp_lease_ip6"] = ip6_info.get("ip", "")
        snapshot["dhcp_lease_prefix6"] = ip6_info.get("prefix", "")
        snapshot["dhcp_lease_gateway6"] = gateway6
        snapshot["ipv6_address"] = (
            f"{snapshot['dhcp_lease_ip6']}/{snapshot['dhcp_lease_prefix6']}"
            if snapshot["dhcp_lease_ip6"] and snapshot["dhcp_lease_prefix6"]
            else snapshot["dhcp_lease_ip6"]
        )
        snapshot["ipv6_mask"] = snapshot["dhcp_lease_prefix6"]
        snapshot["ipv6_gateway"] = gateway6
        if snapshot["dhcp_state"] != "Leased":
            snapshot["dhcp_state"] = "Leased"
            snapshot["dhcp_running"] = True
    elif gateway6:
        snapshot["dhcp_lease_gateway6"] = gateway6

    # v0.5.337 (audit dhcpv6-monitor-in-flight-gate): detect mid-
    # SOLICIT v6 clients and flip state to "Soliciting" so the
    # dhcp_monitor's DORA-in-flight gate (v0.5.229 audit B1) treats
    # them as "handshake in progress" instead of "No Lease → restart
    # every poll." Pre-fix, a v6-only client whose SOLICIT was in
    # flight (server slow, relay hop, first-boot ND resolution)
    # would be killed and restarted every 60s, never completing.
    #
    # Only override the state when v4 isn't already driving the
    # picture — if v4 says "Leased" or v4 says "Requesting" (v4
    # dhclient is mid-DORA), keep that. A dual-stack client with
    # v4 mid-DORA + v6 mid-SOLICIT looks like "Requesting" (single
    # gate; monitor sees it's mid-handshake).
    _v6_enabled = _truthy((dhcp_config or {}).get("ipv6_enabled", False))
    if _v6_enabled and not ip6_info and snapshot["dhcp_state"] in (
        "No Lease", ""
    ):
        dhcp6c_running = _is_dhcp6c_running(interface, container=container)
        if dhcp6c_running:
            snapshot["dhcp_state"] = "Soliciting"
            snapshot["dhcp_running"] = True

    return snapshot


def _flush_ipv4(interface: str, container=None) -> None:
    """Remove all IPv4 addresses from an interface."""
    try:
        _run_command(["ip", "-4", "addr", "flush", "dev", interface], timeout=5, container=container)
        logger.debug("[DHCP] Flushed IPv4 addresses on %s", interface)
    except Exception as exc:
        logger.debug("[DHCP] Failed to flush IPv4 addresses on %s: %s", interface, exc)


def _flush_ipv6(interface: str, container=None) -> None:
    """Remove all non-link-local IPv6 addresses from an interface."""
    try:
        # Get all IPv6 addresses on the interface
        result = _run_command(
            ["ip", "-o", "-6", "addr", "show", "dev", interface],
            timeout=5,
            container=container,
        )
        output = result.stdout.strip()
        if output:
            for line in output.splitlines():
                parts = line.split()
                if "inet6" not in parts:
                    continue
                idx = parts.index("inet6")
                if idx + 1 >= len(parts):
                    continue
                cidr = parts[idx + 1]
                if "/" not in cidr:
                    continue
                ip, prefix = cidr.split("/", 1)
                # v0.5.230 (audit P server-11): link-local is
                # fe80::/10, which covers fe80:: through febf::. The
                # pre-fix `startswith("fe80:")` only matched addresses
                # in the fe80::/16 sub-range, missing fe81..febf.
                # Use ipaddress.IPv6Address.is_link_local so the check
                # matches the actual scope the intent describes.
                try:
                    if ipaddress.IPv6Address(ip).is_link_local:
                        continue
                except (ipaddress.AddressValueError, ValueError):
                    continue
                # Remove the address
                try:
                    _run_command(
                        ["ip", "-6", "addr", "del", f"{ip}/{prefix}", "dev", interface],
                        timeout=5,
                        container=container,
                    )
                    logger.debug("[DHCP] Removed IPv6 address %s/%s from %s", ip, prefix, interface)
                except Exception as del_exc:
                    logger.debug("[DHCP] Failed to remove IPv6 address %s/%s: %s", ip, prefix, del_exc)
        logger.debug("[DHCP] Flushed non-link-local IPv6 addresses on %s", interface)
    except Exception as exc:
        logger.debug("[DHCP] Failed to flush IPv6 addresses on %s: %s", interface, exc)


def _update_device_db(device_db, device_id: str, payload: Dict):
    """Wrapper to guard database updates."""
    try:
        if device_id:
            device_db.update_device(device_id, payload)
    except Exception as exc:
        logger.warning("[DHCP] Failed to update device %s: %s", device_id, exc)


def _get_dhcp_container_name(device_id: str, mode: Optional[str] = None) -> str:
    if mode == "client":
        return f"{DHCP_CLIENT_PREFIX}-{device_id}"
    if mode == "server":
        return f"{DHCP_SERVER_PREFIX}-{device_id}"
    return f"{DHCP_CONTAINER_PREFIX}-{device_id}"


def _get_dhcp_container(device_id: str, mode: Optional[str] = None):
    """Return existing DHCP container if it exists."""
    try:
        # v0.5.420 (audit stream-HH15): HTTP timeout on the docker
        # client so a stuck dockerd socket doesn't pin the Flask
        # worker indefinitely. docker-py's default is None (wait
        # forever). 30s is generous for `containers.get` + `reload`
        # which are HTTP GETs; container.start / .run keep their own
        # longer natural runtime. Same parity concern as FF13/GG6
        # for exec_run.
        client = docker.from_env(timeout=30)
        name = _get_dhcp_container_name(device_id, mode=mode)
        container = client.containers.get(name)
        container.reload()
        return container
    except Exception as exc:
        if isinstance(exc, NotFound):
            logger.debug("[DHCP] DHCP container for device %s not found", device_id)
        else:
            logger.error("[DHCP] Failed to locate DHCP container for device %s: %s", device_id, exc)
        return None


def _ensure_dhcp_container(device_id: str, mode: Optional[str] = None, report: Optional[Dict] = None):
    """Ensure a dedicated DHCP container exists and is running for the device.

    None when it does not; ``report["reason"]`` then says why, if known."""
    report = {} if report is None else report
    try:
        # v0.5.420 (audit stream-HH15): HTTP timeout — see note above.
        client = docker.from_env(timeout=30)
    except Exception as docker_exc:
        logger.error("[DHCP] Failed to connect to Docker daemon: %s", docker_exc, exc_info=True)
        report["reason"] = docker_reason(docker_exc)
        return None
    
    name = _get_dhcp_container_name(device_id, mode=mode)
    logger.info(f"[DHCP] Ensuring DHCP container '{name}' for device {device_id} (mode={mode})")
    try:
        container = client.containers.get(name)
        container.reload()
        logger.info(f"[DHCP] Found existing DHCP container {name} with status: {container.status}")
        if container.status != "running":
            logger.info("[DHCP] Starting existing DHCP container %s", name)
            try:
                container.start()
                time.sleep(2)
                container.reload()
                if container.status != "running":
                    logger.error("[DHCP] Container %s failed to start, status: %s", name, container.status)
                    # Try to get logs for debugging
                    try:
                        logs = container.logs(tail=50).decode('utf-8', errors='ignore')
                        logger.error("[DHCP] Container %s logs (last 50 lines):\n%s", name, logs)
                    except Exception:
                        pass
                    return None
                logger.info(f"[DHCP] Container {name} started, new status: {container.status}")
            except Exception as start_exc:
                logger.error("[DHCP] Failed to start existing container %s: %s", name, start_exc, exc_info=True)
                report["reason"] = docker_reason(start_exc)
                return None
        return container
    except NotFound:
        # Check if Docker image exists before trying to create container
        try:
            logger.info("[DHCP] Checking if Docker image %s exists", DHCP_DOCKER_IMAGE)
            client.images.get(DHCP_DOCKER_IMAGE)
            logger.info("[DHCP] Docker image %s found", DHCP_DOCKER_IMAGE)
        except NotFound:
            # Image missing — auto-build it from the wheel's Dockerfile.
            # The DHCP container reuses the FRR image (_resolve_dhcp_image
            # → _resolve_frr_image), so building the FRR image covers DHCP
            # too. Previously this just errored "build the image first",
            # which broke DHCP-only deployments that never applied a
            # BGP/OSPF device (the only path that lazily built the image).
            # _build_frr_image_now tags both netgen-frr:latest AND
            # ostg-frr:latest, so DHCP_DOCKER_IMAGE resolves afterward for
            # all non-env-override cases.
            logger.warning(
                "[DHCP] Docker image %s not found — auto-building the FRR/DHCP "
                "image from /opt/netgen/Dockerfile.frr (may take 2-3 minutes)...",
                DHCP_DOCKER_IMAGE,
            )
            built = None
            try:
                from utils.frr_docker import _build_frr_image_now
                built = _build_frr_image_now(client, reason="DHCP container needs the FRR image")
            except Exception as build_exc:
                logger.error("[DHCP] Auto-build failed: %s", build_exc, exc_info=True)
            if not built:
                report["reason"] = docker_reason(f"No such image: {DHCP_DOCKER_IMAGE}")
                logger.error(
                    "[DHCP] Image %s not found and auto-build failed. Build manually: "
                    "docker build --network=host -t netgen-frr:latest "
                    "-f /opt/netgen/Dockerfile.frr /opt/netgen",
                    DHCP_DOCKER_IMAGE,
                )
                return None
            # Confirm the resolved name is now present (it is for the
            # netgen-frr / ostg-frr / fallback cases since both tags are
            # written). For an explicit env-var image that we can't build,
            # this will still fail — correctly, since we honour the override.
            try:
                client.images.get(DHCP_DOCKER_IMAGE)
                logger.info("[DHCP] Image %s available after auto-build", DHCP_DOCKER_IMAGE)
            except Exception:
                logger.error(
                    "[DHCP] Auto-build produced %s but the configured DHCP image %s "
                    "is still not resolvable (custom NETGEN_DHCP_IMAGE override?)",
                    built, DHCP_DOCKER_IMAGE,
                )
                return None
        except Exception as img_exc:
            logger.error("[DHCP] Failed to check Docker image %s: %s", DHCP_DOCKER_IMAGE, img_exc, exc_info=True)
            report["reason"] = docker_reason(img_exc)
            return None
        
        try:
            logger.info("[DHCP] Creating DHCP container %s using image %s", name, DHCP_DOCKER_IMAGE)
            container = client.containers.run(
                image=DHCP_DOCKER_IMAGE,
                name=name,
                network_mode="host",
                privileged=True,
                cap_add=['NET_ADMIN', 'NET_RAW', 'NET_BIND_SERVICE'],
                security_opt=['seccomp:unconfined'],
                restart_policy={"Name": "unless-stopped"},
                entrypoint=None,
                command=["sleep", "infinity"],
                healthcheck={"Test": ["CMD-SHELL", "exit 0"]},
                detach=True,
            )
            time.sleep(2)
            container.reload()
            if container.status != "running":
                logger.error("[DHCP] Container %s created but not running, status: %s", name, container.status)
                # Try to get logs for debugging
                try:
                    logs = container.logs(tail=50).decode('utf-8', errors='ignore')
                    logger.error("[DHCP] Container %s logs (last 50 lines):\n%s", name, logs)
                except Exception:
                    pass
                return None
            logger.info(f"[DHCP] Successfully created DHCP container {name} with status: {container.status}")
            return container
        except docker.errors.ImageNotFound as img_not_found:
            logger.error("[DHCP] Docker image %s not found: %s", DHCP_DOCKER_IMAGE, img_not_found)
            report["reason"] = docker_reason(img_not_found)
            return None
        except docker.errors.APIError as api_err:
            logger.error("[DHCP] Docker API error creating container %s: %s", name, api_err, exc_info=True)
            report["reason"] = docker_reason(api_err)
            return None
        except Exception as exc:
            logger.error("[DHCP] Failed to create DHCP container for device %s: %s", device_id, exc, exc_info=True)
            report["reason"] = docker_reason(exc)
            return None
    except Exception as exc:
        logger.error("[DHCP] Error ensuring DHCP container for device %s: %s", device_id, exc, exc_info=True)
        report["reason"] = docker_reason(exc)
        return None


def _stop_dhcp_container(device_id: str, mode: Optional[str] = None, remove: bool = False) -> bool:
    """Stop (and optionally remove) the DHCP container for the device."""
    container = _get_dhcp_container(device_id, mode=mode)
    if not container:
        return False
    try:
        logger.info("[DHCP] Stopping DHCP container %s", container.name)
        container.stop(timeout=5)
        if remove:
            logger.info("[DHCP] Removing DHCP container %s", container.name)
            container.remove(force=True)
        return True
    except Exception as exc:
        logger.warning("[DHCP] Failed to stop DHCP container for device %s: %s", device_id, exc)
        return False


def reap_orphan_dhcp_containers(device_db) -> Dict:
    """v0.5.247 (audit U orphan-container-reap): find and kill DHCP
    containers whose device_id is no longer in the DB.

    Failed / hung / timed-out /api/device/remove calls (a common
    class pre-v0.5.241 when _run_command's container path had no
    timeout enforcement — see v0.5.241 CHANGELOG) left orphan
    `dhcp-client-<uuid>` / `dhcp-server-<uuid>` / `dhcp-frr-<uuid>`
    containers running forever. The DB row eventually got cleared
    (either the operator re-tried the Remove, or the row was
    scrubbed some other way), but nothing ever went back to kill
    the container. Operator on srv06 2026-09-02 saw two
    `dhcp-client-*` containers where only one device existed in
    the DB.

    This helper is safe to call at any time: it enumerates every
    container matching the three DHCP prefixes, extracts the
    device_id suffix, checks the DB, and force-removes any
    container whose device_id is absent. Returns a summary dict
    for logging: `{"scanned": N, "orphans_reaped": M, "errors": [...]}`.

    Prefixes we own: `dhcp-client-`, `dhcp-server-`, `dhcp-frr-`
    (see DHCP_CLIENT_PREFIX / DHCP_SERVER_PREFIX plus the
    frr-companion container the DHCP layer uses).
    """
    result = {"scanned": 0, "orphans_reaped": 0, "orphan_names": [], "errors": []}
    if device_db is None:
        result["errors"].append("device_db is None; skipping orphan reap")
        return result

    _prefixes = (
        f"{DHCP_CLIENT_PREFIX}-",
        f"{DHCP_SERVER_PREFIX}-",
        "dhcp-frr-",
    )
    # Snapshot the current set of known device_ids ONCE — we don't
    # want to race with concurrent device add/remove while iterating.
    try:
        _devs = device_db.get_all_devices() or []
        _known = {d.get("device_id") for d in _devs if d.get("device_id")}
    except Exception as exc:
        result["errors"].append(f"get_all_devices failed: {exc}")
        return result

    try:
        # v0.5.420 (audit stream-HH15): HTTP timeout on docker client.
        client = docker.from_env(timeout=30)
    except Exception as exc:
        result["errors"].append(f"docker.from_env failed: {exc}")
        return result

    try:
        _containers = client.containers.list(all=True)
    except Exception as exc:
        result["errors"].append(f"docker containers.list failed: {exc}")
        return result

    for c in _containers:
        name = c.name or ""
        _pfx = None
        for p in _prefixes:
            if name.startswith(p):
                _pfx = p
                break
        if _pfx is None:
            continue
        result["scanned"] += 1
        _did = name[len(_pfx):]
        if _did in _known:
            continue  # legitimate; leave it alone.
        # Orphan.
        try:
            logger.warning(
                "[DHCP REAP] Orphan container %s — device_id %s not in "
                "DB. Force-removing.",
                name, _did,
            )
            c.remove(force=True)
            result["orphans_reaped"] += 1
            result["orphan_names"].append(name)
        except Exception as exc:
            result["errors"].append(f"{name}: remove failed: {exc}")
            logger.warning(
                "[DHCP REAP] Failed to remove orphan %s: %s", name, exc,
            )
    return result


def _dhclient_config(interface, dhcp_config, container):
    """The file for a dhclient that keeps on asking. Without it, it asks for a
    minute and then sleeps for five: a server that was started after its client
    was not noticed for so long. The DHCP server also sees the device's name.
    Only in our container, a host has a file of its own. None: without one."""
    if not container:
        return None
    path = os.path.join(DHCLIENT_LEASE_DIR, f"dhclient-{interface}.conf")
    lines = ["timeout 60;", "retry 5;", "initial-interval 2;", "backoff-cutoff 10;"]
    name = re.sub(r"[^A-Za-z0-9]+", "-", str((dhcp_config or {}).get("hostname") or ""))[:63].strip("-")
    if name:
        lines.append(f'send host-name "{name}";')
    text = "\n".join(lines)
    try:
        done = _run_command(["/bin/sh", "-c", f"cat <<'EOF' > {shlex.quote(path)}\n{text}\nEOF"],
                            container=container, timeout=5)
        if done.returncode == 0:
            return path
        logger.warning("[DHCP] %s not written: %s", path, done.stderr.strip())
    except Exception as exc:
        logger.warning("[DHCP] %s not written: %s", path, exc)
    return None


def start_dhcp_client(
    device_db,
    device_id: str,
    interface: str,
    dhcp_config: Optional[Dict] = None,
    timeout: int = 20,
    container=None,
) -> Dict:
    """
    Start a DHCP client on the interface (inside the device container if provided).

    Returns a status dict with success flag and metadata.
    """
    # v0.5.221: normalize the interface string BEFORE any OS call.
    # Several callers in run_tgen_server.py (`apply_device`,
    # `start_device`) pass the DISPLAY form ``vlan200@ens2f0np0``
    # instead of the kernel form ``vlan200`` (see the pair
    # ``iface_name`` / ``iface_name_for_commands`` at line ~4375-4379
    # of run_tgen_server.py). The display form exceeds Linux
    # IFNAMSIZ (16 bytes including NUL) and ``if_nametoindex()``
    # returns ENODEV — so dhclient/dnsmasq silently fail to bind,
    # exit, and the operator sees ``dhcp_state="Failed"`` (client)
    # or the monitor writes ``dhcp_state="Server Down"`` (server)
    # while ``docker ps`` still shows the DHCP container as
    # ``(healthy)`` (the healthcheck is just ``exit 0``).
    # Fixing every call site would be 5+ edits and would leave the
    # entry-points brittle to new callers — normalise at the
    # boundary instead.
    interface = _normalize_iface_name(interface)
    # v0.5.219 (audit fix C3): explicitly clear dhcp_manual_override
    # here so an operator-initiated Stop->Start doesn't leave the DHCP
    # monitor blind for up to 120s. Pre-fix, ``stop_dhcp_services``
    # stamped ``dhcp_manual_override=True`` at every stop but no start
    # path ever cleared it, so if a subsequent Start silently failed
    # (dhclient exited before lease, etc.) the monitor's 120s guard
    # kept skipping the device instead of noticing and writing
    # dhcp_state="Failed". Writing the clear here — before we even
    # attempt the start — closes that window.
    if device_id:
        _update_device_db(
            device_db,
            device_id,
            {
                "dhcp_manual_override": False,
                "dhcp_manual_override_time": None,
            },
        )

    # Verify interface exists before proceeding
    if not _verify_interface_exists(interface, container=container):
        error_msg = f"Interface {interface} not found in container/host. Cannot start DHCP client."
        logger.error(f"[DHCP] {error_msg}")
        _update_device_db(
            device_db,
            device_id,
            {
                "dhcp_mode": "client",
                "dhcp_state": "Failed",
                "dhcp_running": False,
                "last_dhcp_check": datetime.now(timezone.utc).isoformat(),
            },
        )
        return {"success": False, "error": error_msg}
    
    _ensure_paths(container=container)
    pidfile_v4 = os.path.join(DHCLIENT_PID_DIR, f"dhclient-{interface}-ipv4.pid")
    leasefile_v4 = os.path.join(DHCLIENT_LEASE_DIR, f"dhclient-{interface}-ipv4.leases")
    pidfile_v6 = os.path.join(DHCLIENT_PID_DIR, f"dhclient-{interface}-ipv6.pid")
    leasefile_v6 = os.path.join(DHCLIENT_LEASE_DIR, f"dhcp6c-{interface}.leases")

    # v0.5.313 (audit dhcp-lease-stale-on-reapply): clear the stale
    # lease-surface fields in the DB BEFORE spawning dhclient/dhcp6c.
    # Operator hit this after editing a DHCP-client device to change
    # its interface (vlan30 → new iface): the OLD lease IP
    # (192.16.30.105) kept showing in the row's IPv4 column until
    # (or unless) the new lease landed. Root cause: the DB row's
    # dhcp_lease_ip / _mask / _gateway / _ip6 / _prefix6 / _gateway6
    # persist runtime lease state; the poll refresh reads them into
    # device_info and the display code shows "<addr> (leased)".
    # After an interface change, those fields describe a lease that
    # no longer exists on the new interface. Clearing here means
    # the next poll (within 30 s) sees empty → shows blank until
    # the new dhclient's lease lands and repopulates. If the new
    # lease succeeds quickly the operator may see a brief blank
    # window; that's honest — the old lease is gone.
    if device_id:
        _update_device_db(
            device_db,
            device_id,
            {
                "dhcp_lease_ip": "",
                "dhcp_lease_mask": "",
                "dhcp_lease_gateway": "",
                "dhcp_lease_server": "",
                "dhcp_lease_expires": None,
                "dhcp_lease_subnet": "",
                # v0.5.302 v6 lease surface — same treatment.
                "dhcp_lease_ip6": "",
                "dhcp_lease_prefix6": "",
                "dhcp_lease_gateway6": "",
            },
        )

    ipv4_enabled = _truthy(dhcp_config.get("ipv4_enabled", True)) if dhcp_config else True
    ipv6_enabled = _truthy(dhcp_config.get("ipv6_enabled", True)) if dhcp_config else True

    ipv4_result = {"success": False, "error": "IPv4 skipped"}
    ipv6_result = {"success": False, "error": "IPv6 skipped"}

    lease_timeout = int(dhcp_config.get("timeout", timeout)) if dhcp_config else timeout

    if ipv4_enabled:
        try:
            if _runs(pidfile_v4, container):
                _run_command(
                    ["dhclient", "-4", "-r", "-pf", pidfile_v4, "-lf", leasefile_v4, interface],
                    timeout=5,
                    container=container,
                )
        except Exception as exc:
            logger.debug("[DHCP] dhclient release error (safe to ignore): %s", exc)

        # v0.5.240 (audit U client-restart): sweep any surviving
        # dhclient bound to this interface before spawning a fresh
        # one. `dhclient -r` only touches the pidfile's ONE PID;
        # a stale / mismatched pidfile leaves stragglers that would
        # fight the new dhclient for the same interface. Without
        # this sweep, `Restart DHCP` doesn't actually restart —
        # it accumulates. See _kill_stale_dhclients() for detail.
        _kill_stale_dhclients(interface, container=container)

        # The script that dhclient runs gives its default route this metric.
        cmd_v4 = ["dhclient", "-4", "-nw", "-pf", pidfile_v4, "-lf", leasefile_v4,
                  "-e", f"IF_METRIC={CLIENT_ROUTE_METRIC}"]
        config = _dhclient_config(interface, dhcp_config, container)
        if config:
            cmd_v4 += ["-cf", config]
        cmd_v4.append(interface)

        ipv4_exec = _run_command(cmd_v4, timeout=10, container=container)
        if ipv4_exec.returncode != 0:
            ipv4_result = {"success": False, "error": ipv4_exec.stderr.strip()}
        else:
            ip_info = None
            deadline = time.time() + lease_timeout
            while time.time() < deadline:
                ip_info = _parse_ipv4(interface, container=container)
                if ip_info:
                    break
                time.sleep(1)
            if not ip_info:
                ipv4_result = {"success": False, "error": "Lease timeout"}
            else:
                gateway = _parse_gateway(interface, container=container, device_id=device_id) or ""
                lease_subnet = ""
                try:
                    ip_val = ip_info.get("ip")
                    mask_val = ip_info.get("mask")
                    if ip_val and mask_val:
                        lease_subnet = str(ipaddress.IPv4Interface(f"{ip_val}/{mask_val}").network)
                except Exception as exc:
                    logger.debug("[DHCP] Failed to derive lease subnet for %s: %s", interface, exc)

                # If the device has been provisioned into a Linux VRF,
                # move dhclient's default route out of the main table
                # into the VRF table — see _migrate_dhcp_route_to_vrf
                # for the why.
                if gateway:
                    _migrate_dhcp_route_to_vrf(
                        device_id, interface, gateway,
                        family="ipv4", container=container,
                    )

                lease_info = {
                    "dhcp_mode": "client",
                    "dhcp_state": "Leased",
                    "dhcp_running": True,
                    "dhcp_lease_ip": ip_info.get("ip", ""),
                    "dhcp_lease_mask": ip_info.get("mask", ""),
                    "dhcp_lease_gateway": gateway,
                    "dhcp_lease_server": "",
                    "dhcp_lease_expires": None,
                    "dhcp_lease_subnet": lease_subnet,
                    "last_dhcp_check": datetime.now(timezone.utc).isoformat(),
                    "ipv4_address": f"{ip_info.get('ip')}/{ip_info.get('mask')}",
                    "ipv4_mask": ip_info.get("mask"),
                    "ipv4_gateway": gateway,
                }
                _update_device_db(device_db, device_id, lease_info)
                ipv4_result = {"success": True, "ip": ip_info.get("ip"), "mask": ip_info.get("mask"), "gateway": gateway}

    if ipv6_enabled:
        # Flush existing IPv6 addresses (except link-local) to ensure DHCP client actively requests a lease
        _flush_ipv6(interface, container=container)

        # v0.5.309 (audit dhcpv6-lease-e2e): disable SLAAC autoconf on
        # the interface before spawning dhcp6c. Pre-fix, if the paired
        # DHCPv6 server on the same L2 emits Router Advertisement with
        # a Prefix Information Option (dnsmasq `enable-ra`), the
        # client kernel auto-generates a SLAAC address from that
        # prefix. That lands on the interface ALONGSIDE the
        # dhcp6c-obtained lease. `_pick_global_ipv6` iterates in the
        # order `ip -o -6 addr show` returns and may pick the SLAAC-
        # derived address instead of the actual DHCPv6 lease —
        # user-visible symptom: `dhcp_lease_ip6` in the DB and the
        # Devices tab's IPv6 column show a non-pool address (e.g.
        # 2001:db8:30::5e25:73ff:fe3f:3056 derived from MAC) instead
        # of the lease (2001:db8:30::100).
        #
        # v0.5.346 (audit dhcpv6-client-accept-ra-vs-autoconf):
        # v0.5.309 disabled BOTH accept_ra AND autoconf to prevent
        # SLAAC from racing dhcp6c. But `accept_ra=0` blocks the
        # kernel from processing RAs at ALL — which means:
        #   * no `<prefix>/64 dev <if> proto ra` connected route
        #     (client can't reach any host in the pool subnet
        #     directly, only self via /128 DHCPv6 lease)
        #   * no `default via <router-linklocal> dev <if> proto ra`
        #     (client can't egress the subnet)
        # Operator on srv06 2026-09-15: device6 leased
        # 2001:db8:30::1f3/128 via DHCPv6 but had ZERO IPv6 routes
        # in the VRF beyond fe80/64 + the /128 host. Fix required
        # `sysctl net.ipv6.conf.vlan40.accept_ra=2` (accept even
        # with forwarding=1, which netgen sets on VRF-slaved
        # interfaces) to make routes appear. Also `forwarding=1`
        # is netgen's default for these interfaces, so the kernel's
        # "hosts accept RAs (=1), routers don't (=0)" default flips
        # accept_ra to 0 auto-magically — hence need =2 to override.
        #
        # New behavior:
        #   * autoconf=0     : blocks SLAAC address derivation from
        #                      PIO — keeps dhcp6c authoritative for
        #                      addresses. v0.5.309's original intent.
        #   * accept_ra=2    : kernel STILL processes RAs, installs
        #                      the on-link /64 connected route and
        #                      the default route via router link-
        #                      local — even with forwarding=1.
        # Best-effort: sysctl failure is logged but doesn't block
        # the lease request. Restored in stop_dhcp_client so a
        # subsequent v4-only apply doesn't inherit v6 lockdown.
        for _sysctl_key, _sysctl_val in (
            (f"net.ipv6.conf.{interface}.accept_ra", "2"),
            (f"net.ipv6.conf.{interface}.autoconf", "0"),
        ):
            try:
                _run_command(
                    ["sysctl", "-w", f"{_sysctl_key}={_sysctl_val}"],
                    timeout=3, container=container,
                )
            except Exception as _sysctl_exc:
                logger.debug(
                    "[DHCP] v0.5.346: sysctl %s=%s failed on %s "
                    "(RA processing / SLAAC guard may not fire): %s",
                    _sysctl_key, _sysctl_val, interface, _sysctl_exc,
                )

        # v0.5.360 (audit D10 apply-v6-wait-too-short): v6 SOLICIT/
        # ADVERTISE/REQUEST/REPLY is slower than v4 DISCOVER/OFFER,
        # especially through a relay agent. Operator-observed on
        # srv06 2026-09-19: default lease_timeout=20s expired while
        # dhcp6c was still mid-SOLICIT, start_dhcp_client stamped
        # state=Failed + dhcp_last_error="no global IPv6 observed",
        # and no code path reconciled it back to Leased once dhclient
        # completed asynchronously. Floor the v6 deadline at 30s to
        # give SOLICIT enough headroom in the common case. Operators
        # who NEED longer via `timeout` in dhcp_config still get it.
        lease_deadline = time.time() + max(lease_timeout, 30)
        addr6 = None

        if _command_exists("dhcp6c", container=container):
            # Use wide-DHCPv6 client (dhcp6c) for SLAAC/DHCPv6 PD support
            dhcp6_conf = f"/etc/dhcp/dhcp6c-{interface}.conf"
            dhcp6_cmd = ["dhcp6c", "-c", dhcp6_conf, "-p", pidfile_v6, interface]
            # Write dhcp6c config file
            try:
                dhcp6_conf_content = (
                    'interface {iface} {\n'
                    '    send rapid-commit;\n'
                    '    request domain-name-servers;\n'
                    '    script "/etc/dhcp/dhcp6c-script";\n'
                    '};\n'
                    '\n'
                    'id-assoc pd 0 {\n'
                    '    prefix-interface {iface} {\n'
                    '        sla-id 0;\n'
                    '        sla-len 0;\n'
                    '    };\n'
                    '};\n'
                ).format(iface=interface)
                if container:
                    # v0.5.420 (audit stream-HH7): shlex.quote the
                    # heredoc redirect target so a path with shell
                    # metachars can't inject commands.
                    _run_command(
                        ["/bin/sh", "-c", f"cat <<'EOF' > {shlex.quote(str(dhcp6_conf))}\n{dhcp6_conf_content.strip()}\nEOF"],
                        container=container,
                        timeout=5,
                    )
                else:
                    with open(dhcp6_conf, "w") as fh:
                        fh.write(dhcp6_conf_content.strip() + "\n")
            except Exception as exc:
                logger.warning("[DHCP] Failed to write dhcp6c config for %s: %s", interface, exc)

            # v0.5.338 (audit dhcpv6-stragglers-sweep): pre-fix used
            # `pkill -f "dhcp6c.*{interface}"` — an unanchored
            # substring match (vlan1 → vlan10 collision, same class
            # of bug v0.5.218 fix M rejected for dhclient). Also a
            # single pkill leaks orphans across Restart cycles.
            # `_kill_stale_dhcp6c` uses whole-token argv match and
            # SIGKILLs survivors, mirroring v0.5.240's dhclient
            # sweep.
            _kill_stale_dhcp6c(interface, container=container)

            dhcp6_exec = _run_command(dhcp6_cmd, timeout=10, container=container)
            if dhcp6_exec.returncode != 0:
                ipv6_result = {"success": False, "error": dhcp6_exec.stderr.strip()}
            else:
                # v0.5.360 (audit D10 apply-v6-wait-too-short):
                # pre-fix, the dhcp6c branch called `_parse_ipv6`
                # ONCE immediately after spawn — but dhcp6c returns
                # from spawn before SOLICIT completes, so the parse
                # ran against link-local-only state and reported
                # "no global IPv6 observed". Poll the same way the
                # dhclient-6 fallback branch below does, up to
                # lease_deadline (v0.5.360 also floors that at 30s).
                # Prefer a global address; keep polling if only
                # link-local is present so far.
                while time.time() < lease_deadline:
                    parsed = _parse_ipv6(interface, container=container)
                    if parsed and _pick_global_ipv6(parsed):
                        addr6 = parsed
                        break
                    time.sleep(1)
        else:
            logger.info("[DHCP] dhcp6c not found; falling back to dhclient -6 for %s", interface)
            try:
                if _runs(pidfile_v6, container):
                    _run_command(
                        ["dhclient", "-6", "-r", "-pf", pidfile_v6, "-lf", leasefile_v6, interface],
                        timeout=5,
                        container=container,
                    )
            except Exception as exc:
                logger.debug("[DHCP] dhclient -6 release error (safe to ignore): %s", exc)

            cmd_v6 = ["dhclient", "-6", "-nw", "-pf", pidfile_v6, "-lf", leasefile_v6, interface]

            dhcp6_exec = _run_command(cmd_v6, timeout=10, container=container)
            if dhcp6_exec.returncode != 0:
                ipv6_result = {"success": False, "error": dhcp6_exec.stderr.strip()}
            else:
                # v0.5.360 (audit D10 apply-v6-wait-too-short):
                # pre-fix, the break condition was `if parsed:` —
                # but `_parse_ipv6` returns link-local too, which
                # is always present after iface-up. First poll
                # would break with only link-local, downstream
                # `_pick_global_ipv6` would fail, and we'd stamp
                # "no global IPv6 observed" seconds after Apply
                # — before dhclient completed SOLICIT. Now: require
                # a GLOBAL address before breaking, so the loop
                # keeps polling until dhclient's REPLY lands.
                while time.time() < lease_deadline:
                    parsed = _parse_ipv6(interface, container=container)
                    if parsed and _pick_global_ipv6(parsed):
                        addr6 = parsed
                        break
                    time.sleep(1)

        if not addr6:
            ipv6_result = {"success": False, "error": "IPv6 lease not observed"}
        else:
            # v0.5.302 (IPv6 DHCP client): persist the leased v6 into
            # device_db in the same shape as the v4 branch above.
            # Pre-fix start_dhcp_client parsed addr6 into a local
            # variable and never wrote it to the DB, so the UI's
            # IPv6 column stayed blank even when the DHCPv6 lease
            # was live on the wire.
            global6 = _pick_global_ipv6(addr6)
            if global6:
                gateway6 = _parse_gateway6(
                    interface, container=container, device_id=device_id
                ) or ""
                # Best-effort VRF migration for v6 too — dhclient -6
                # / dhcp6c install default routes into main table,
                # which is invisible to sockets bound to the device's
                # VRF (same shape as the v4 fix at line 2676).
                if gateway6:
                    _migrate_dhcp_route_to_vrf(
                        device_id, interface, gateway6,
                        family="ipv6", container=container,
                    )
                v6_lease_info = {
                    "dhcp_lease_ip6": global6.get("ip", ""),
                    "dhcp_lease_prefix6": global6.get("prefix", ""),
                    "dhcp_lease_gateway6": gateway6,
                    "ipv6_address": (
                        f"{global6.get('ip')}/{global6.get('prefix')}"
                        if global6.get("ip") and global6.get("prefix")
                        else global6.get("ip", "")
                    ),
                    "ipv6_mask": global6.get("prefix", ""),
                    "ipv6_gateway": gateway6,
                }
                _update_device_db(device_db, device_id, v6_lease_info)
                ipv6_result = {
                    "success": True,
                    "addresses": addr6,
                    "ip6": global6.get("ip", ""),
                    "prefix6": global6.get("prefix", ""),
                    "gateway6": gateway6,
                }
            else:
                ipv6_result = {
                    "success": False,
                    "error": "no global IPv6 observed (only link-local)",
                    "addresses": addr6,
                }

    # v0.5.350 (audit dual-stack-partial-success-hidden): pre-fix,
    # `success = ipv4_result.success OR ipv6_result.success` — a
    # dual-stack client where v4 leased but v6 failed (or vice
    # versa) got `dhcp_state="Leased"` with NO `dhcp_last_error`,
    # so the UI showed green and the operator had no signal about
    # the failed family. Now compute per-family enable/success and
    # emit a specific state:
    #   * Fully Leased  — every enabled family succeeded
    #   * Partial       — some but not all enabled families succeeded
    #                     (dhcp_last_error carries the failed side)
    #   * Failed        — no enabled family succeeded
    #   * No Lease      — no family was enabled (defensive)
    _v4_ok = bool(ipv4_result.get("success"))
    _v6_ok = bool(ipv6_result.get("success"))
    _v4_wanted = ipv4_enabled
    _v6_wanted = ipv6_enabled
    _wanted = [f for f, on in (("v4", _v4_wanted), ("v6", _v6_wanted)) if on]
    _leased = [
        f for f, on, ok in
        (("v4", _v4_wanted, _v4_ok), ("v6", _v6_wanted, _v6_ok))
        if on and ok
    ]
    _failed_msgs = []
    if _v4_wanted and not _v4_ok:
        _failed_msgs.append(
            f"IPv4: {ipv4_result.get('error') or 'no lease'}"
        )
    if _v6_wanted and not _v6_ok:
        _failed_msgs.append(
            f"IPv6: {ipv6_result.get('error') or 'no global IPv6 observed'}"
        )

    if not _wanted:
        _new_state = "No Lease"
        success = False
    elif len(_leased) == len(_wanted):
        _new_state = "Leased"
        success = True
    elif _leased:
        _new_state = "Leased (partial)"
        success = True
    else:
        _new_state = "Failed"
        success = False

    _db_update = {
        "dhcp_mode": "client",
        "dhcp_state": _new_state,
        "dhcp_running": success,
        "last_dhcp_check": datetime.now(timezone.utc).isoformat(),
    }
    # Surface the failed-family message via dhcp_last_error so the
    # UI's Last-Error tooltip shows the operator WHICH family broke.
    # Clear it when all wanted families succeeded so the tooltip
    # doesn't stick.
    if _failed_msgs:
        _db_update["dhcp_last_error"] = " | ".join(_failed_msgs)
    else:
        _db_update["dhcp_last_error"] = ""
    _update_device_db(device_db, device_id, _db_update)
    return {"success": success, "ipv4": ipv4_result, "ipv6": ipv6_result}


def stop_dhcp_client(device_db, device_id: str, interface: str, container=None) -> Dict:
    """Stop a running DHCP client on the interface.

    v0.5.218 (audit fix K): pre-fix this only issued
    ``dhclient -4 -r`` and wiped IPv4 DB fields. The matching
    IPv6 daemons (``dhcp6c`` on containers where it's installed,
    or ``dhclient -6`` on the fallback path in start_dhcp_client)
    were never terminated. Symptom: after "Stop DHCP" the DHCPv6
    daemon kept its lease active on the interface indefinitely,
    the IPv6 address stuck around, and the next Start DHCP
    spawned a second daemon that fought the first. Fix: release
    both v4 and v6 dhclient PID files, kill any lingering
    ``dhcp6c`` bound to this interface (anchored pattern —
    ``re.escape`` on the interface name to avoid the "eth1
    matches eth10" collision we track separately in bug M),
    flush non-link-local IPv6 addresses via _flush_ipv6, and
    clear the IPv6-side DB fields (ipv6_address / ipv6_mask /
    ipv6_gateway) alongside the IPv4 ones so the row's IPv6
    columns don't retain the stale lease info.
    """
    # v0.5.221: normalize display form vlan200@ens2f0np0 → vlan200.
    interface = _normalize_iface_name(interface)
    # Every way to stop a client ends here. Its container goes; the server
    # keeps its address.
    from utils.frr_docker import is_the_servers
    _drop_unmarked_client_route(device_db, device_id, interface)
    if is_the_servers(interface, device_id):
        logger.error(
            "[DHCP] %s keeps its addresses: the server is reached over it",
            interface,
        )
        _update_device_db(device_db, device_id, {
            "dhcp_state": "Stopped", "dhcp_running": False,
            "dhcp_lease_expires": None,
            **dict.fromkeys((
                "dhcp_last_error", "dhcp_lease_ip", "dhcp_lease_mask",
                "dhcp_lease_gateway", "dhcp_lease_subnet", "dhcp_lease_ip6",
                "dhcp_lease_prefix6", "dhcp_lease_gateway6"), "")})
        return {"success": True}
    # v0.5.229 (audit B2): pidfile shape mismatch. start_dhcp_client
    # writes `dhclient-{iface}-ipv4.pid` (line 1399); the release
    # here previously read `dhclient-{iface}.pid` (no suffix), so
    # `dhclient -4 -r` couldn't find the running client and
    # silently failed to release the lease. The subsequent
    # _flush_ipv4 yanked the address unilaterally, leaving the
    # server-side lease DB "leased" until natural expiry — a
    # subsequent Start on ANY host would collide until then.
    # Also try the pre-fix path as a fallback for lingering
    # dhclients started before this fix landed.
    pidfile_v4_suffixed = os.path.join(DHCLIENT_PID_DIR, f"dhclient-{interface}-ipv4.pid")
    pidfile_v4_legacy   = os.path.join(DHCLIENT_PID_DIR, f"dhclient-{interface}.pid")
    for _pf in (pidfile_v4_suffixed, pidfile_v4_legacy):
        try:
            if _runs(_pf, container):
                _run_command(["dhclient", "-4", "-r", "-pf", _pf, "-lf", os.path.join(
                    DHCLIENT_LEASE_DIR, f"dhclient-{interface}-ipv4.leases"), interface],
                    timeout=5, container=container)
        except Exception as exc:
            logger.debug("[DHCP] dhclient -4 release error (pf=%s): %s", _pf, exc)

    # v0.5.218: v6 dhclient release — mirrors the pidfile shape
    # start_dhcp_client uses on the dhclient -6 fallback path.
    pidfile_v6 = os.path.join(DHCLIENT_PID_DIR, f"dhclient-{interface}-ipv6.pid")
    try:
        if _runs(pidfile_v6, container):
            _run_command(
                ["dhclient", "-6", "-r", "-pf", pidfile_v6, "-lf", os.path.join(
                    DHCLIENT_LEASE_DIR, f"dhcp6c-{interface}.leases"), interface],
                timeout=5, container=container,
            )
    except Exception as exc:
        logger.debug("[DHCP] dhclient -6 release error: %s", exc)

    # v0.5.420 (audit stream-HH6): the v0.5.218 pkill above lived
    # here with pattern `dhcp6c.*(^|\\s){re.escape(interface)}(\\s|$)`.
    # Python's `\\s` emits `\s` into the regex, but pkill's POSIX
    # ERE engine does NOT recognize `\s` as whitespace shorthand —
    # the pattern matched `(^|s)iface(s|$)` literally, which almost
    # never fires. The real whole-token argv match happens in
    # `_kill_stale_dhcp6c()` immediately below (v0.5.351); this
    # dead pkill was pure code smell and misled anyone reading
    # the stop path. Removed.

    # v0.5.351 (audit stop-client-v6-stragglers-sweep): mirror the
    # v0.5.240 v4 straggler sweep for dhcp6c. The single-pkill above
    # reads one pattern and misses forked/orphaned dhcp6c parents
    # the same way v0.5.240's `_kill_stale_dhclients` fix documents
    # for dhclient. Without this, repeated Restart cycles accumulate
    # orphan dhcp6c (parallel to the v4 bug fixed in v0.5.240) and
    # the next Start's dhcp6c fights them. v0.5.338 added
    # `_kill_stale_dhcp6c` for the START-path; add it here so STOP
    # is symmetric.
    _kill_stale_dhcp6c(interface, container=container)

    # v0.5.240 (audit U client-restart): defensive sweep after the
    # per-pidfile release. dhclient -r reads ONE pidfile and only
    # kills that entry; stale-pidfile / mismatched-pidfile-name /
    # orphaned-fork paths leak the old dhclient. Without this sweep,
    # the next Start (or Restart) spawns a second concurrent
    # dhclient and they fight until neither can lease. See
    # _kill_stale_dhclients() for the full context (srv06 observed
    # 3 duplicate dhclients on vlan30 after ~3 restart cycles).
    _kill_stale_dhclients(interface, container=container)

    # v0.5.351 (audit stop-client-accept-ra-restore): v0.5.346's
    # start-path set `accept_ra=2` + `autoconf=0` to let RA install
    # on-link + default routes while dhcp6c stayed authoritative
    # for addresses. The comment there promised "restored in stop"
    # but no restore actually existed. Symptom: after Stop DHCP the
    # iface's SLAAC stays disabled indefinitely; a subsequent role
    # (or a v4-only re-apply on the same container) inherits the
    # v6 lockdown. Restore both sysctls to `1` — the Linux default
    # for a host interface (accept_ra=1 means "accept if forwarding
    # off"; when netgen later sets forwarding=1 for a v4 protocol
    # role, kernel auto-flips accept_ra back to 0 which is correct
    # for that role). Best-effort: sysctl failure is logged.
    for _sysctl_key in (
        f"net.ipv6.conf.{interface}.accept_ra",
        f"net.ipv6.conf.{interface}.autoconf",
    ):
        try:
            _run_command(
                ["sysctl", "-w", f"{_sysctl_key}=1"],
                timeout=3, container=container,
            )
        except Exception as _sysctl_exc:
            logger.debug(
                "[DHCP] v0.5.351: sysctl %s=1 restore failed on %s: %s "
                "(non-fatal; next role will overwrite regardless)",
                _sysctl_key, interface, _sysctl_exc,
            )

    _flush_ipv4(interface, container=container)
    # v0.5.218: also flush non-link-local IPv6 addresses so a
    # stale lease doesn't stick around on the interface.
    _flush_ipv6(interface, container=container)

    _update_device_db(
        device_db,
        device_id,
        {
            "dhcp_state": "Stopped",
            "dhcp_running": False,
            # v0.5.359 D8: clear dhcp_last_error on Stop so a stale
            # failure message from a prior cycle doesn't stick and
            # confuse the next Apply's status readout. Same reasoning
            # as the twin fix in stop_dhcp_server. stop_dhcp_client
            # always reaches this line on success (any hard failure
            # earlier raises), so unconditional clear is safe.
            "dhcp_last_error": "",
            "dhcp_lease_ip": "",
            "dhcp_lease_mask": "",
            "dhcp_lease_gateway": "",
            "dhcp_lease_server": "",
            "dhcp_lease_expires": None,
            "dhcp_lease_subnet": "",
            "ipv4_address": "",
            "ipv4_mask": "",
            "ipv4_gateway": "",
            # v0.5.218 (audit fix K): clear the IPv6 side too —
            # the pre-fix DB write left ipv6_address/mask/gateway
            # holding the stale lease, and the UI kept showing
            # the DHCPv6 address on a "Stopped" row.
            "ipv6_address": "",
            "ipv6_mask": "",
            "ipv6_gateway": "",
            # v0.5.302 (IPv6 DHCP client): also clear the mirror
            # lease fields start_dhcp_client now populates, so a
            # Stop leaves NO stale DHCPv6 lease anywhere in the
            # DB row (same reason v4's dhcp_lease_ip/mask/gateway
            # are cleared here).
            "dhcp_lease_ip6": "",
            "dhcp_lease_prefix6": "",
            "dhcp_lease_gateway6": "",
            "last_dhcp_check": datetime.now(timezone.utc).isoformat(),
        },
    )
    return {"success": True}


def start_dhcp_server(
    device_db,
    device_id: str,
    interface: str,
    dhcp_config: Dict,
    container=None,
) -> Dict:
    """Start a dnsmasq DHCP server bound to interface."""
    # v0.5.221: normalize interface — see start_dhcp_client's
    # equivalent block for the full rationale (display form
    # vlan200@ens2f0np0 exceeds IFNAMSIZ, if_nametoindex fails,
    # dnsmasq silently exits, monitor writes Server Down).
    interface = _normalize_iface_name(interface)

    # v0.5.292 (audit anchor-interface-reconcile): callers pass
    # the top-level device.interface (typically the parent NIC,
    # e.g. `ens2f0np0`), but the dnsmasq template + operator
    # intent lives in dhcp_config.interface (typically the subif,
    # e.g. `vlan10`). Pre-fix, `_ensure_ipv4_address` was called
    # with the PARENT — anchor landed on ens2f0np0 while dnsmasq
    # bound to vlan10. Result on srv06 2026-09-11 (v0.5.291
    # running): the whole v0.5.290 DAD guard was defeated
    # because DAD probed the parent (untagged) — the switch's
    # relay-agent IP `192.16.30.1` lives on VLAN 10 tagged and
    # doesn't reply to untagged ARP → DAD returned False →
    # anchor proceeded on the wrong interface → DHCP kept
    # breaking despite v0.5.287-291 all landing correctly.
    #
    # Reconcile: if dhcp_config.interface is a distinct
    # subinterface of the passed `interface`, prefer it. That
    # keeps _ensure_ipv4_address, DAD probes, local-table
    # entries, and dnsmasq'''s bind ALL on the same iface. Falls
    # back to the passed parent when dhcp_config.interface is
    # absent or equal (backward compatible for existing devices
    # that don'''t declare a subif in their dhcp_config).
    _cfg_iface = _normalize_iface_name(
        (dhcp_config or {}).get("interface") or ""
    )
    if _cfg_iface and _cfg_iface != interface:
        _parent = _iface_parent(_cfg_iface, container=container)
        if _parent == interface:
            logger.info(
                "[DHCP] v0.5.292 anchor-iface reconcile: caller "
                "passed parent %s but dhcp_config.interface=%s "
                "(subif of %s). Using %s for anchor + DAD to "
                "match dnsmasq'''s bind interface.",
                interface, _cfg_iface, interface, _cfg_iface,
            )
            interface = _cfg_iface
    # v0.5.219 (audit fix C3): mirror the client-path clear — see
    # start_dhcp_client's block for the full rationale. Any explicit
    # server Start supersedes the manual_override guard that
    # stop_dhcp_services stamped, so the monitor can observe the new
    # dnsmasq (or its failure) immediately instead of after 120s.
    if device_id:
        _update_device_db(
            device_db,
            device_id,
            {
                "dhcp_manual_override": False,
                "dhcp_manual_override_time": None,
            },
        )

    # v0.5.293 (audit stale-conf-sweep): scavenge stale
    # /etc/dnsmasq.d/ostg-<other-iface>.conf files for THIS device.
    # Pre-v0.5.292 the iface parameter was whatever the caller
    # passed (parent NIC vs subif) — start_dhcp_server wrote
    # /etc/dnsmasq.d/ostg-<that-iface>.conf. After v0.5.292 the
    # reconcile picks the subif, so we write a NEW conf file
    # (ostg-vlan10.conf), but the OLD one (ostg-ens2f0np0.conf)
    # persists in the container. Symptom on srv06 2026-09-11:
    # container's baked entrypoint launched
    # `dnsmasq --conf-file=/etc/dnsmasq.d/ostg-ens2f0np0.conf`
    # on restart → dnsmasq bound to the parent NIC, ignored the
    # v0.5.289 bind-dynamic config, silently dropped every relayed
    # DHCP frame.
    #
    # Sweep: list ostg-*.conf, delete any whose iface doesn't
    # match the current one. Cheap; runs on every start; makes
    # v0.5.292 reconcile durable across container restarts.
    try:
        _keep_conf = f"ostg-{interface}.conf"
        _existing = _run_command(
            [
                "/bin/sh", "-c",
                "ls /etc/dnsmasq.d/ostg-*.conf 2>/dev/null || true",
            ],
            timeout=5, container=container,
        )
        _files = [
            _f.strip() for _f in (getattr(_existing, "stdout", "") or "").splitlines()
            if _f.strip()
        ]
        for _f in _files:
            _basename = _f.rsplit("/", 1)[-1]
            if _basename == _keep_conf:
                continue
            try:
                _run_command(
                    ["rm", "-f", _f],
                    timeout=5, container=container,
                )
                logger.info(
                    "[DHCP] v0.5.293 stale-conf sweep: removed %s "
                    "(current iface=%s, keeps only %s)",
                    _f, interface, _keep_conf,
                )
            except Exception as _rm_exc:
                logger.debug(
                    "[DHCP] Failed to remove stale conf %s: %s "
                    "(non-fatal)", _f, _rm_exc,
                )
    except Exception as _sweep_exc:
        logger.debug(
            "[DHCP] stale-conf sweep raised: %s (non-fatal)",
            _sweep_exc,
        )

    if not _verify_interface_exists(interface, container=container):
        error_msg = f"Interface {interface} not found in container/host. Cannot start DHCP server."
        logger.error(f"[DHCP] {error_msg}")
        # v0.5.217 (audit fix F): mirror start_dhcp_client — write
        # dhcp_state="Failed" + dhcp_running=False before every
        # failure return. Pre-fix, the DB kept the previous
        # "Server Running" reading and the UI showed a green DHCP
        # pill even though dnsmasq never launched.
        _update_device_db(
            device_db,
            device_id,
            {
                "dhcp_mode": "server",
                "dhcp_state": "Failed",
                "dhcp_running": False,
                "dhcp_last_error": error_msg,  # v0.5.222: surface to UI
                "last_dhcp_check": datetime.now(timezone.utc).isoformat(),
            },
        )
        return {"success": False, "error": error_msg}

    _ensure_paths(container=container)

    ipv4_enabled = _truthy(dhcp_config.get("ipv4_enabled", True))
    ipv6_enabled = _truthy(dhcp_config.get("ipv6_enabled", False))

    pool_start = dhcp_config.get("pool_start") if ipv4_enabled else None
    pool_end = dhcp_config.get("pool_end") if ipv4_enabled else None
    gateway = dhcp_config.get("gateway", "") if ipv4_enabled else ""
    # v0.5.245 (audit U relay-mode): when the pool is served via a
    # DHCP relay (client's segment is L3-remote), the server must
    # NOT anchor an IP in the pool subnet on its own interface AND
    # must route to the pool subnet via the relay's IP on the
    # server segment (NOT via the pool's client-side gateway,
    # which is unreachable from the server). Two configs come out
    # of one string field so the operator only fills what they
    # actually know: relay's IP that the SERVER can reach.
    relay_return_hop = (
        dhcp_config.get("relay_return_hop", "") if ipv4_enabled else ""
    )
    if relay_return_hop:
        logger.info(
            "[DHCP] Server device in RELAY mode (return-hop=%s). "
            "Pool subnet is remote — no interface anchor, pool "
            "routes install via the return-hop.",
            relay_return_hop,
        )

    lease_hours_raw = dhcp_config.get("lease_time", dhcp_config.get("lease_hours", 24))
    try:
        lease_hours = int(lease_hours_raw)
    except (TypeError, ValueError):
        lease_hours = 24
    lease_seconds = max(60, lease_hours * 3600)

    additional_pools = _normalize_additional_pools(
        dhcp_config.get("additional_pools") if ipv4_enabled else []
    )
    dhcp_config["additional_pools"] = additional_pools

    ipv6_pool_start = str(
        dhcp_config.get("ipv6_pool_start")
        or dhcp_config.get("pool_start_v6")
        or ""
    ).strip()
    ipv6_pool_end = str(
        dhcp_config.get("ipv6_pool_end")
        or dhcp_config.get("pool_end_v6")
        or ""
    ).strip()
    ipv6_prefix = str(
        dhcp_config.get("ipv6_prefix")
        or dhcp_config.get("ipv6_prefix_length")
        or dhcp_config.get("ipv6_prefix_len")
        or ""
    ).strip()
    ipv6_server_ip = str(
        dhcp_config.get("ipv6_server_ip")
        or dhcp_config.get("ipv6_server")
        or ""
    ).strip()
    ipv6_gateway = str(dhcp_config.get("ipv6_gateway") or "").strip()
    ipv6_routes_raw = dhcp_config.get("ipv6_gateway_route") or dhcp_config.get("ipv6_gateway_routes")
    ipv6_lease_raw = dhcp_config.get("ipv6_lease_time") or dhcp_config.get("lease_time_v6")
    try:
        ipv6_lease_seconds = int(ipv6_lease_raw) if ipv6_lease_raw is not None else lease_seconds
    except (TypeError, ValueError):
        ipv6_lease_seconds = lease_seconds
    ipv6_lease_seconds = max(60, ipv6_lease_seconds)

    if ipv4_enabled and not (pool_start and pool_end) and not additional_pools:
        ipv4_enabled = False
        logger.info("[DHCP] Disabling IPv4 DHCP for %s due to missing pool range", device_id)

    if ipv6_enabled and (not ipv6_pool_start or not ipv6_pool_end or not ipv6_prefix):
        logger.warning(
            "[DHCP] IPv6 DHCP requested for %s but pool_start/pool_end/prefix missing; disabling IPv6",
            device_id,
        )
        ipv6_enabled = False

    if not ipv4_enabled and not ipv6_enabled:
        # v0.5.223: distinguish "no pool attached" from actual
        # dnsmasq crashes. Pre-fix this branch wrote
        # dhcp_state="Failed" — indistinguishable from a real
        # launch failure (dnsmasq crashed, interface missing,
        # etc.), so operators couldn't tell config-incomplete
        # apart from a real bug. "No Pool" reads correctly:
        # nothing failed, the device just has no pool attached
        # (common after the v0.5.218 Delete-key detach action).
        # v0.5.228: name the visible button ("Attach Pool" in the DHCP
        # subtab toolbar) — pre-fix this named a button label that
        # didn't exist in the UI, and the buttons were icon-only
        # anyway, so operators had no way to find it.
        err = (
            "No DHCP pool attached — click the 'Attach Pool' button in "
            "the DHCP subtab toolbar to attach a named pool, or Edit "
            "the device to set a Pool Start / Pool End range directly."
        )
        _update_device_db(
            device_db,
            device_id,
            {
                "dhcp_mode": "server",
                "dhcp_state": "No Pool",
                "dhcp_running": False,
                "dhcp_last_error": err,  # v0.5.222: surface to UI
                "last_dhcp_check": datetime.now(timezone.utc).isoformat(),
            },
        )
        return {
            "success": False,
            "error": "DHCP server requires at least one of IPv4 or IPv6 pool to be configured",
        }

    # v0.5.222: ensure the interface actually has an IPv4 address
    # in the pool's subnet before launching dnsmasq. dnsmasq's
    # ``bind-interfaces`` + ``dhcp-range`` requires a matching
    # address on the interface; without one it exits with "no
    # interface with address ..." and start_dhcp_server writes
    # dhcp_state="Failed". Pre-fix this only worked when the
    # operator had explicitly set an IPv4 on the device via Add
    # Device, or when a prior apply had assigned one. Now
    # start_dhcp_server owns the assignment: prefer the operator's
    # gateway (if it fits in the pool subnet), else use the pool
    # subnet's ``.1``.
    if ipv4_enabled and pool_start and pool_end:
        assigned = _ensure_ipv4_address(
            interface, pool_start, pool_end,
            gateway=gateway, ipv4_mask="",
            container=container,
            relay_return_hop=relay_return_hop,  # v0.5.245: skip anchor in relay mode
        )
        if assigned:
            logger.info("[DHCP] Server-mode IPv4 anchor on %s: %s",
                        interface, assigned)

    # v0.5.235 (audit B1): anchor EACH additional pool's subnet too.
    # Pre-fix, only the primary pool got an interface IP —
    # additional_pools on DIFFERENT subnets never got the anchor,
    # dnsmasq refused to serve those ranges with "no address range
    # available for..." Devices with ONLY additional_pools (no
    # primary) skipped the anchor entirely (guard was `pool_start
    # and pool_end`). Iterate over additional_pools and anchor each.
    # De-dup: skip a pool whose subnet already got anchored above
    # (e.g. additional pool in the same /24 as the primary).
    if ipv4_enabled and additional_pools:
        _anchored_subnets = set()
        if pool_start and pool_end:
            try:
                _p = ipaddress.ip_network(f"{pool_start}/24", strict=False)
                _anchored_subnets.add(str(_p))
            except (ValueError, ipaddress.AddressValueError):
                pass
        for _add_pool in additional_pools:
            _add_start = _add_pool.get("pool_start")
            _add_end = _add_pool.get("pool_end")
            if not (_add_start and _add_end):
                continue
            try:
                _add_net = ipaddress.ip_network(f"{_add_start}/24", strict=False)
            except (ValueError, ipaddress.AddressValueError):
                continue
            _add_key = str(_add_net)
            if _add_key in _anchored_subnets:
                continue
            _anchored_subnets.add(_add_key)
            _add_gw = _add_pool.get("gateway") or ""
            # v0.5.245: per-pool relay override (defaults to the
            # server device's relay_return_hop when the individual
            # pool didn't set one).
            _add_relay = _add_pool.get("relay_return_hop") or relay_return_hop
            _add_assigned = _ensure_ipv4_address(
                interface, _add_start, _add_end,
                gateway=_add_gw, ipv4_mask="",
                container=container,
                relay_return_hop=_add_relay,
            )
            if _add_assigned:
                logger.info(
                    "[DHCP] Server-mode IPv4 additional-pool anchor on %s: %s (pool=%s-%s)",
                    interface, _add_assigned, _add_start, _add_end,
                )

    if ipv6_enabled and ipv6_prefix:
        # v0.5.335 (audit dhcpv6-relay-mode-anchor-collision): skip
        # the v6 pool anchor when the pool subnet is L3-REMOTE from
        # the server's own interface — the v4 side has had this
        # relay-mode carve-out since v0.5.245 (`relay_return_hop`)
        # but v6 kept unconditionally anchoring, which for cross-
        # subnet setups adds a pool-subnet IP to the server's iface
        # that collides with the upstream L3-hop's own IP.
        #
        # Operator on srv06 2026-09-15: device5 on vlan20
        # (2001:db8:20::2/64) serving pool 2001:db8:30::100-1ff for
        # DHCPv6 clients on vlan40 (behind QFX relay). Auto-anchor
        # added `2001:db8:30::1/64` to vlan20 (server's own iface)
        # — but that's ALSO the QFX's irb.40 IP. Two effects:
        #   1. Duplicate address on the L2 (both srv06's vlan20 and
        #      QFX's irb.40 claim 2001:db8:30::1).
        #   2. Kernel installs connected route
        #      `2001:db8:30::/64 dev vlan20 proto kernel` in the
        #      default table. When dnsmasq (bound via bind-dynamic
        #      to vlan20) sends the relay-reply to source
        #      2001:db8:30::1, kernel resolves it via the newly-
        #      added connected route → ND on vlan20 → answers
        #      itself → reply never reaches the QFX relay →
        #      DHCPv6 client on vlan40 never leases.
        #
        # Detect L3-remote pools by comparing the pool's IPv6
        # network with the interface's own IPv6 subnets (link-local
        # excluded). Direct-attached devices (server + clients on
        # same L2) still get the anchor — that's the v0.5.230 case
        # which is correct.
        # v0.5.339 (audit dhcpv6-l3remote-authoritative-source): the
        # v0.5.335 detection used the iface's RUNTIME v6 subnets — but
        # the very bug it was supposed to fix (stale pool-subnet
        # anchor on the iface, left by a pre-v0.5.335 apply) makes
        # the iface CONTAIN the pool subnet, so remote-detection
        # flips to "direct-attached" and the sweep never runs.
        # Chicken-and-egg observed on srv06 2026-09-15: after upgrade
        # to v0.5.338, `2001:db8:30::1/64` was still stuck on vlan20,
        # arp_monitor re-anchored every tick, and start_dhcp_server's
        # DAD probe reached self via the stale route and mis-refused
        # the fresh apply.
        #
        # Fix: use the DEVICE's operator-declared `ipv6_address`
        # (from device_db) as the source of truth for "what subnet
        # does the server device sit on?" — that's operator intent,
        # invariant to runtime anchor drift. If the pool subnet
        # overlaps the DEVICE'S subnet → direct-attached. Otherwise
        # → relay mode.
        #
        # Fall back to the v0.5.335 runtime-iface check only when
        # device_db lookup is unavailable (test harness, dry-run
        # without a real device row) — that path still has the
        # chicken-and-egg but at least matches pre-v0.5.339 behavior.
        _pool_is_l3_remote = False
        try:
            _pool_net = ipaddress.IPv6Network(
                f"{ipv6_pool_start}/{ipv6_prefix}", strict=False,
            )
            _device_v6_addr = ""
            _device_v6_pfx = ""
            try:
                _device_row = (
                    device_db.get_device(device_id)
                    if device_db and device_id
                    else None
                )
                if _device_row:
                    _dev_ipv6_raw = str(
                        _device_row.get("ipv6_address") or ""
                    ).strip()
                    if _dev_ipv6_raw:
                        if "/" in _dev_ipv6_raw:
                            _device_v6_addr, _device_v6_pfx = (
                                _dev_ipv6_raw.split("/", 1)
                            )
                        else:
                            _device_v6_addr = _dev_ipv6_raw
                            _device_v6_pfx = "64"
            except Exception as _row_exc:
                logger.debug(
                    "[DHCP] v0.5.339 device_db lookup for L3-remote "
                    "check failed for %s: %s (non-fatal; falling back "
                    "to runtime-iface check)",
                    device_id, _row_exc,
                )

            if _device_v6_addr and _device_v6_pfx:
                # Authoritative source: device's declared subnet.
                try:
                    _dev_net = ipaddress.IPv6Network(
                        f"{_device_v6_addr}/{_device_v6_pfx}",
                        strict=False,
                    )
                    _pool_is_l3_remote = not _pool_net.overlaps(_dev_net)
                    logger.info(
                        "[DHCP] v0.5.339 L3-remote check for device "
                        "%s: pool %s/%s vs device subnet %s → "
                        "l3_remote=%s (source: device_db.ipv6_address)",
                        device_id, ipv6_pool_start, ipv6_prefix,
                        _dev_net, _pool_is_l3_remote,
                    )
                except (ipaddress.AddressValueError, ValueError):
                    _device_v6_addr = ""  # trigger runtime fallback
                    _device_v6_pfx = ""

            if not _device_v6_addr:
                # Fallback: v0.5.335 runtime-iface check. Only
                # reached when device_db is absent or the device
                # row has no ipv6_address.
                _iface_v6_nets = []
                for _entry in (_parse_ipv6(interface, container=container) or []):
                    _e_ip = _entry.get("ip") or ""
                    _e_pfx = _entry.get("prefix")
                    if not _e_ip or _e_pfx in (None, ""):
                        continue
                    try:
                        if ipaddress.IPv6Address(_e_ip).is_link_local:
                            continue
                        _iface_v6_nets.append(
                            ipaddress.IPv6Network(
                                f"{_e_ip}/{_e_pfx}", strict=False,
                            )
                        )
                    except (ipaddress.AddressValueError, ValueError):
                        continue
                if _iface_v6_nets:
                    _pool_is_l3_remote = not any(
                        _pool_net.overlaps(_n) for _n in _iface_v6_nets
                    )
        except (ipaddress.AddressValueError, ValueError) as _remote_check_exc:
            logger.debug(
                "[DHCP] v0.5.335 pool-remote check failed for %s/%s: %s "
                "(non-fatal; falling through to direct-attached anchor path)",
                ipv6_pool_start, ipv6_prefix, _remote_check_exc,
            )

        if _pool_is_l3_remote:
            logger.info(
                "[DHCP] v0.5.335 device %s: pool %s/%s is L3-REMOTE "
                "from server iface %s — skipping v6 anchor (relay "
                "mode; pool subnet lives on the upstream relay, "
                "not the server).",
                device_id, ipv6_pool_start, ipv6_prefix, interface,
            )
            # v0.5.335 cleanup: a pre-fix apply may have already
            # attached a pool-subnet IP to this iface. Sweep any
            # iface IPv6 addresses that live in the pool subnet —
            # they can only be leftovers from the old auto-anchor
            # code path, since no legitimate direct-attached
            # configuration reaches this branch (we're in relay
            # mode). Non-link-local only; link-locals are kernel-
            # managed.
            # v0.5.420 (audit stream-HH16): intersect with the
            # candidate set we WOULD have added, not just "any
            # non-link-local address inside the pool subnet". Pre-fix
            # the sweep removed ANY IPv6 address on the interface
            # that happened to fall inside the pool subnet — even
            # ones the operator installed by hand (static test IP,
            # dual-role iface, prior non-netgen tooling). The v4
            # side already does this safely via
            # `_remove_matching_ipv4_anchors` (see v0.5.239 + HH13);
            # the v6 relay-mode sweep was the odd one out.
            _candidates = _collect_ipv6_anchor_candidates(dhcp_config)
            _candidate_ips = {_c[0] for _c in _candidates}
            try:
                for _entry in (_parse_ipv6(interface, container=container) or []):
                    _stale_ip = _entry.get("ip") or ""
                    _stale_pfx = _entry.get("prefix")
                    if not _stale_ip or _stale_pfx in (None, ""):
                        continue
                    try:
                        if ipaddress.IPv6Address(_stale_ip).is_link_local:
                            continue
                        if ipaddress.IPv6Address(_stale_ip) not in _pool_net:
                            continue
                        if _stale_ip not in _candidate_ips:
                            logger.warning(
                                "[DHCP] v0.5.420 HH16: relay-mode sweep "
                                "for %s found non-candidate anchor %s/%s "
                                "in pool subnet; NOT removing (likely "
                                "operator-installed; pre-fix would have "
                                "deleted it).",
                                interface, _stale_ip, _stale_pfx,
                            )
                            continue
                        _remove_ipv6_address(
                            interface, _stale_ip, str(_stale_pfx),
                            container=container,
                        )
                        logger.info(
                            "[DHCP] v0.5.335 device %s: removed "
                            "stale pool-subnet anchor %s/%s from "
                            "%s (leftover from pre-v0.5.335 "
                            "apply).",
                            device_id, _stale_ip, _stale_pfx, interface,
                        )
                    except (ipaddress.AddressValueError, ValueError):
                        continue
            except Exception as _stale_sweep_exc:
                logger.debug(
                    "[DHCP] v0.5.335 stale-anchor sweep raised for "
                    "%s: %s (non-fatal)",
                    interface, _stale_sweep_exc,
                )
        else:
            # v0.5.230 (audit P server-10): auto-derive IPv6 server IP
            # from the pool subnet when the operator didn't supply one,
            # matching the IPv4-side v0.5.222 fix. Pre-fix, an IPv6-only
            # pool with no explicit server_ip failed to bind with the
            # same "no interface with matching address" that IPv4 was
            # fixed to avoid.
            _v6_ip = ipv6_server_ip
            if not _v6_ip and ipv6_pool_start:
                # v0.5.337 (audit dhcpv6-server-ip-gateway-collision):
                # mirror the v0.5.287 Fix A gateway-skip iterator from
                # the v4 derivation (`_derive_server_ip_from_pool` at
                # line ~1148). Pre-fix, if the operator's ipv6_gateway
                # happened to be the first host of the pool subnet
                # (common relay-agent shape — e.g. QFX irb.30 =
                # 2001:db8:30::1, pool 2001:db8:30::10-100), netgen
                # claimed the gateway's IP on its own iface. Same
                # class of bug as v0.5.287 Fix A on the v4 side.
                _gw6_addr = None
                if ipv6_gateway:
                    try:
                        _gw6_addr = ipaddress.IPv6Address(ipv6_gateway)
                    except (ipaddress.AddressValueError, ValueError):
                        _gw6_addr = None
                try:
                    _v6_net = ipaddress.IPv6Network(
                        f"{ipv6_pool_start}/{ipv6_prefix}", strict=False,
                    )
                    # v0.5.357 (audit v6-hosts-generator-explosion):
                    # NEVER `list(_v6_net.hosts())` on a v6 network
                    # — a /64 materializes 2^64-2 addresses and
                    # hangs the process. See the twin fix in
                    # `_collect_ipv6_anchor_candidates::_add_first_host`.
                    # v0.5.337's non-gateway iterator only needs to
                    # peek at the first two candidates (the gateway
                    # is at most one of them); compute them directly.
                    if _v6_net.prefixlen >= 128:
                        _hosts6 = [_v6_net.network_address]
                    elif _v6_net.prefixlen == 127:
                        _hosts6 = [
                            _v6_net.network_address,
                            _v6_net.network_address + 1,
                        ]
                    else:
                        # prefix <= 126: first two usable hosts are
                        # network_address + 1 and + 2 (the Subnet-
                        # Router Anycast at network_address is
                        # excluded).
                        _hosts6 = [
                            _v6_net.network_address + 1,
                            _v6_net.network_address + 2,
                        ]
                    if _hosts6:
                        # v0.5.337: iterate hosts and take the first
                        # non-gateway one. Preserves the ::1-first
                        # preference in the common case (gateway not
                        # inside pool subnet) and correctly picks the
                        # next when gateway sits at the head.
                        for _h6 in _hosts6:
                            if _gw6_addr is None or _h6 != _gw6_addr:
                                _v6_ip = str(_h6)
                                break
                        if not _v6_ip:
                            logger.warning(
                                "[DHCP] v0.5.337: pool subnet %s has no "
                                "non-gateway host for the IPv6 server "
                                "anchor (every candidate equals "
                                "gateway=%s). Skipping v6 anchor — the "
                                "operator must widen the pool or "
                                "change the gateway.",
                                _v6_net, ipv6_gateway,
                            )
                    else:
                        _cand = _v6_net.network_address
                        if _gw6_addr is None or _cand != _gw6_addr:
                            _v6_ip = str(_cand)
                    if _v6_ip:
                        logger.info(
                            "[DHCP] Derived IPv6 server IP %s from pool %s (no explicit ipv6_server_ip)",
                            _v6_ip, _v6_net,
                        )
                except (ipaddress.AddressValueError, ValueError) as _v6_exc:
                    logger.warning(
                        "[DHCP] Could not derive IPv6 server IP from pool %s/%s: %s",
                        ipv6_pool_start, ipv6_prefix, _v6_exc,
                    )
            if _v6_ip:
                # v0.5.337 (audit dhcpv6-dad-before-anchor): probe DAD
                # before claiming the address. `_ensure_ipv6_address`
                # calls `ip -6 addr add` blindly — the kernel then
                # runs DAD asynchronously, and a conflict shows up as
                # `dadfailed` on the address only AFTER dnsmasq has
                # already tried to bind. This mirrors v0.5.290 for v4
                # (`_probe_ip_conflict` before add). See _v6_dad_
                # probe / _v6_dad_poll helpers.
                _v6_conflict = _v6_probe_conflict(
                    interface, _v6_ip, container=container,
                )
                if _v6_conflict:
                    logger.warning(
                        "[DHCP] v0.5.337 device %s: refusing to anchor "
                        "%s/%s on %s — DAD found the address is "
                        "already claimed on the wire (%s). dnsmasq "
                        "would bind to a duplicate IP and break the "
                        "L2. Fix the pool config to pick a different "
                        "server IP, or resolve the external claimant.",
                        device_id, _v6_ip, ipv6_prefix, interface,
                        _v6_conflict,
                    )
                    _update_device_db(
                        device_db,
                        device_id,
                        {
                            "dhcp_last_error": (
                                f"IPv6 anchor {_v6_ip} already claimed "
                                f"on {interface} (DAD conflict: "
                                f"{_v6_conflict})"
                            ),
                            "last_dhcp_check": datetime.now(timezone.utc).isoformat(),
                        },
                    )
                else:
                    _v6_anchor_ok = _ensure_ipv6_address(
                        interface, _v6_ip, ipv6_prefix, container=container,
                    )
                    if not _v6_anchor_ok:
                        # v0.5.337 (audit dhcpv6-anchor-failure-surface):
                        # v4 path surfaces anchor failure via
                        # dhcp_last_error (v0.5.222); v6 path was
                        # dropping the bool return on the floor. Mirror
                        # the surfacing so the UI's Last-Error column
                        # tells the operator why v6 dnsmasq bind will
                        # imminently fail.
                        _update_device_db(
                            device_db,
                            device_id,
                            {
                                "dhcp_last_error": (
                                    f"IPv6 anchor {_v6_ip}/{ipv6_prefix} "
                                    f"failed to attach to {interface} — "
                                    f"see server log for `ip -6 addr add` "
                                    f"stderr. dnsmasq v6 bind will fail."
                                ),
                                "last_dhcp_check": datetime.now(timezone.utc).isoformat(),
                            },
                        )
                    else:
                        _v6_dad_poll(
                            interface, _v6_ip, device_id, device_db,
                            container=container,
                        )
                        # v0.5.338 (audit dhcpv6-vrf-connected-route-check):
                        # mirror v0.5.275's v4 VRF connected-route post-
                        # check. Kernel usually installs the v6 connected
                        # route in the VRF's table automatically when the
                        # iface is VRF-slaved, but some race conditions
                        # (interface flap during enslavement, VRF just
                        # created) skip it. Silent egress failure from the
                        # VRF is the resulting bug. Probe and heal.
                        try:
                            _vrf_v6 = _detect_iface_vrf(
                                interface, container=container,
                            )
                            if _vrf_v6:
                                _v6_pool_net_str = str(
                                    ipaddress.IPv6Network(
                                        f"{_v6_ip}/{ipv6_prefix}",
                                        strict=False,
                                    )
                                )
                                if not _vrf_has_connected_route_v6(
                                    _vrf_v6, _v6_pool_net_str, interface,
                                    container=container,
                                ):
                                    logger.info(
                                        "[DHCP] v0.5.338 VRF %s missing "
                                        "v6 connected %s dev %s (kernel "
                                        "auto-install didn't fire) — "
                                        "installing explicitly",
                                        _vrf_v6, _v6_pool_net_str, interface,
                                    )
                                    _run_command(
                                        [
                                            "ip", "-6", "route", "add",
                                            _v6_pool_net_str, "dev", interface,
                                            "proto", "kernel", "metric", "256",
                                            "vrf", _vrf_v6,
                                        ],
                                        timeout=5, container=container,
                                    )
                        except Exception as _v6_route_exc:
                            logger.debug(
                                "[DHCP] v0.5.338 v6 VRF-route post-check "
                                "failed for %s on %s: %s",
                                _v6_ip, interface, _v6_route_exc,
                            )

                        # v0.5.338 (audit dhcpv6-local-host-route-check):
                        # mirror v0.5.282's v4 local-table probe. If the
                        # kernel skipped auto-installing `local <ip>/128
                        # dev lo table local`, inbound frames to this
                        # address get treated as martian and dropped.
                        # Rare but silently lethal — dnsmasq bind
                        # succeeds and log shows nothing.
                        try:
                            if not _v6_has_local_host_route(
                                _v6_ip, container=container,
                            ):
                                logger.info(
                                    "[DHCP] v0.5.338 v6 local-table "
                                    "missing local %s (kernel didn't "
                                    "auto-install) — installing explicitly",
                                    _v6_ip,
                                )
                                _run_command(
                                    [
                                        "ip", "-6", "route", "add",
                                        "local", f"{_v6_ip}/128",
                                        "dev", interface,
                                        "table", "local",
                                    ],
                                    timeout=5, container=container,
                                )
                        except Exception as _v6_local_exc:
                            logger.debug(
                                "[DHCP] v0.5.338 v6 local-host-route "
                                "post-check failed for %s: %s",
                                _v6_ip, _v6_local_exc,
                            )

    pidfile = os.path.join(DNSMASQ_PID_DIR, f"dnsmasq-{interface}.pid")
    leasefile = os.path.join(DNSMASQ_LEASE_DIR, f"dnsmasq-{interface}.leases")
    conffile = os.path.join(DNSMASQ_CONF_DIR, f"ostg-{interface}.conf")
    logfile = os.path.join(DNSMASQ_LOG_DIR, f"dnsmasq-{interface}.log")

    config_lines = [
        f"interface={interface}",
        # v0.5.233: skip loopback binding. With the pre-v0.5.289
        # bind-interfaces + interface=vlan10 combo, dnsmasq's DNS
        # resolver tried to bind to lo's addresses (127.0.0.1 +
        # any other globally-scoped IPs on lo — netgen assigns
        # per-device loopback IPs like 192.255.10.3 to lo).
        # Excluding lo explicitly sidesteps it. Still emitted
        # under bind-dynamic (v0.5.289) as defense-in-depth even
        # though `port=0` already disables the DNS side.
        "except-interface=lo",
        # v0.5.289 (VRF socket isolation): switched from
        # bind-interfaces → bind-dynamic. `bind-interfaces` binds
        # sockets to specific IP addresses via bind(). Those
        # sockets live in the DEFAULT VRF's binding table. For
        # DHCP-server devices whose subif (e.g. vlan10) is slaved
        # to a per-device VRF (`vrf-<device-id>`), packets arrive
        # via the VRF's routing table and the kernel's socket
        # lookup is restricted to sockets bound in that VRF (or
        # bound to the specific interface via SO_BINDTODEVICE).
        # dnsmasq's default-VRF-bound socket didn't match →
        # kernel silently dropped every relayed DHCP request.
        #
        # Operator symptom on srv06 2026-09-11 (v0.5.288 running,
        # DHCP-server on vlan10 in vrf-2ab19c928e6, switch
        # relaying DHCP client requests from vlan30 via
        # giaddr=192.16.30.1): tcpdump on ens2f0np0 showed
        # DHCPDISCOVERs arriving tagged VLAN 10, dnsmasq's log
        # stayed silent across dozens of attempts, dhclient
        # timed out with "No DHCPOFFERS received."
        #
        # `bind-dynamic` uses SO_BINDTODEVICE per interface. The
        # socket then joins the VRF that owns the interface, and
        # the kernel delivers packets from that VRF to it. Also
        # dynamically follows IP add/remove on the interface,
        # eliminating the "stale binding after ip addr del"
        # class of bug that bind-interfaces suffered from
        # (previously required a dnsmasq restart to shed old
        # bindings).
        #
        # dnsmasq itself emitted a LOUD WARNING recommending
        # bind-dynamic on every startup we did with bind-
        # interfaces. Ignored for 288 ships; finally listening.
        "bind-dynamic",
        # v0.5.233: disable the DNS resolver entirely. netgen uses
        # dnsmasq strictly for DHCP; there's no reason for a DNS
        # port to be open per device, and it removes a second source
        # of bind-address confusion.
        "port=0",
        "dhcp-authoritative",
        f"dhcp-leasefile={leasefile}",
        f"pid-file={pidfile}",
        f"log-facility={logfile}",
    ]
    if ipv4_enabled:
        # v0.5.246 (audit U dnsmasq-range): helper to derive the
        # netmask that covers [start, end] as one supernet — same
        # logic _ensure_ipv4_address uses. dnsmasq REQUIRES an
        # explicit netmask when the dhcp-range's subnet isn't on
        # any local interface, which is exactly the case in
        # v0.5.245 relay mode (we skip the anchor by design). For
        # direct-attached pools the netmask is redundant but
        # harmless — dnsmasq will accept it either way.
        def _pool_netmask(_start: str, _end: str) -> Optional[str]:
            try:
                _s = ipaddress.IPv4Address(_start)
                _e = ipaddress.IPv4Address(_end)
            except (ValueError, ipaddress.AddressValueError):
                return None
            for _prefixlen in range(32, 7, -1):
                _cand = ipaddress.IPv4Network(f"{_start}/{_prefixlen}", strict=False)
                if _e in _cand:
                    return str(_cand.netmask)
            return None

        if pool_start and pool_end:
            _pri_mask = _own_netmask_of_pool(
                interface, pool_start, pool_end, container) or _pool_netmask(pool_start, pool_end)
            if _pri_mask:
                config_lines.append(
                    f"dhcp-range={pool_start},{pool_end},{_pri_mask},{lease_seconds}s"
                )
            else:
                config_lines.append(
                    f"dhcp-range={pool_start},{pool_end},{lease_seconds}s"
                )
        # v0.5.229 (audit U server-4): honor per-pool lease_time and
        # gateway on additional pools. Pre-fix, both were normalized
        # into the pool dict at line 242-244 and then thrown away
        # here — clients in additional-pool subnets ended up with
        # the primary pool's lease and default gateway, which for a
        # different /24 is the wrong router.
        for pool in additional_pools:
            extra_start = pool.get("pool_start")
            extra_end = pool.get("pool_end")
            if not (extra_start and extra_end):
                continue
            extra_lease = pool.get("lease_time") or lease_seconds
            extra_gw = pool.get("gateway")
            _extra_mask = _own_netmask_of_pool(
                interface, extra_start, extra_end, container) or _pool_netmask(extra_start, extra_end)
            # v0.5.246 (audit U dnsmasq-range): emit EITHER a tagged
            # dhcp-range (when the pool has its own gateway that
            # differs from the global option-3) OR an untagged
            # dhcp-range — NEVER BOTH. Pre-fix, both lines were
            # appended for a gateway-carrying pool, and dnsmasq
            # rejects two dhcp-range statements that cover the
            # exact same subnet as an outright config error (or
            # serves the last-wins one and ignores the tag). This
            # caused the second pool to silently mis-serve leases
            # with the wrong (global) gateway even when the pool
            # had a per-pool gateway configured. dnsmasq's
            # per-range option scoping only works when the range
            # itself carries the tag, so choose the tagged form
            # for gateway-bearing pools.
            if extra_gw:
                _tag = f"pool_{extra_start.replace('.', '_')}"
                if _extra_mask:
                    config_lines.append(
                        f"dhcp-range=set:{_tag},{extra_start},{extra_end},{_extra_mask},{extra_lease}s"
                    )
                else:
                    config_lines.append(
                        f"dhcp-range=set:{_tag},{extra_start},{extra_end},{extra_lease}s"
                    )
                config_lines.append(f"dhcp-option=tag:{_tag},3,{extra_gw}")
            else:
                if _extra_mask:
                    config_lines.append(
                        f"dhcp-range={extra_start},{extra_end},{_extra_mask},{extra_lease}s"
                    )
                else:
                    config_lines.append(
                        f"dhcp-range={extra_start},{extra_end},{extra_lease}s"
                    )
        # v0.5.315 (audit dhcp-pool-router-vs-relay-return-hop):
        # `pool_router` is the router IP advertised to clients in the
        # DHCP OFFER (option 3). It's DIFFERENT from `gateway` (the
        # server device's own iface gateway) and from `relay_return_hop`
        # (the server-side hop back to the relay). Pre-fix, we emitted
        # `dhcp-option=3,<iface_gateway>` regardless of mode:
        #
        #   direct-attached: server + clients share L2 → iface gateway
        #     IS the client's gateway → no problem.
        #
        #   relay-mode: pool subnet is L3-REMOTE from the server. The
        #     server's iface gateway is on the SERVER'S subnet (e.g.
        #     172.16.30.1), which is UNREACHABLE from clients living on
        #     the pool subnet (e.g. 192.16.30.0/24). Clients received
        #     an OFFER whose router option pointed to an off-subnet
        #     address that dhclient couldn't ARP → no default route
        #     installed → `dhcp_lease_gateway` stayed EMPTY in the DB
        #     → gateway column blank in the UI → client had a lease
        #     but no L3 egress. Operator hit this on srv06 2026-09-14
        #     with device4 (leased 192.16.30.105 but blank gateway
        #     because dnsmasq sent `dhcp-option=3,172.16.30.1`).
        #
        # Fix: prefer explicit `pool_router` (client-subnet gateway,
        # entered in the DHCP-server dialog's new "Pool Router" field),
        # fall back to `gateway` for backward compat (direct-attached
        # devices, and pre-v0.5.315 configs that never had the new
        # field). No-op when neither is set.
        pool_router = (dhcp_config.get("pool_router", "") or "").strip() if ipv4_enabled else ""
        router_option = pool_router or gateway
        if router_option:
            if pool_router and pool_router != gateway:
                logger.info(
                    "[DHCP] Server device: dhcp-option=3 uses explicit "
                    "pool_router=%s (client-subnet gateway) instead of "
                    "iface gateway=%r — this is correct for RELAY-mode "
                    "servers where the pool subnet is L3-remote.",
                    pool_router, gateway,
                )
            config_lines.append("dhcp-option=3," + router_option)

    ipv6_gateway_routes = []
    if ipv6_enabled:
        if "enable-ra" not in config_lines:
            config_lines.append("enable-ra")
        config_lines.append(
            f"dhcp-range={ipv6_pool_start},{ipv6_pool_end},{ipv6_prefix},{ipv6_lease_seconds}s"
        )
        # v0.5.229 (audit U server-3): the second field of ra-param is
        # the RA router lifetime in seconds; RFC 4861 says 0 means
        # "NOT a default router". Pre-fix, every RA told clients not
        # to install a default route via this box regardless of what
        # the operator put in ipv6_gateway. Emit `enable-ra` alone
        # (dnsmasq defaults to 1800s lifetime when ra-param is
        # omitted) unless the operator explicitly opted out via
        # ipv6_gateway="none".
        _v6_gw = (ipv6_gateway or "").strip().lower()
        if _v6_gw == "none":
            # Explicit "do not advertise self as router" — keep the
            # legacy lifetime=0 form so the operator can still get
            # this behavior if they need it.
            config_lines.append(f"ra-param={interface},0,0")
        # else: leave enable-ra with the default 1800s lifetime; the
        # kernel will advertise the interface's link-local as the
        # default router, which is what clients need to install a
        # default route.
        if ipv6_routes_raw:
            if isinstance(ipv6_routes_raw, str):
                ipv6_gateway_routes = [
                    token.strip()
                    for token in ipv6_routes_raw.replace(";", ",").split(",")
                    if token and token.strip()
                ]
            elif isinstance(ipv6_routes_raw, (list, tuple, set)):
                ipv6_gateway_routes = [str(token).strip() for token in ipv6_routes_raw if str(token).strip()]
            else:
                route_token = str(ipv6_routes_raw).strip()
                if route_token:
                    ipv6_gateway_routes = [route_token]

    try:
        if container:
            config_payload = "\n".join(config_lines) + "\n"
            # v0.5.420 (audit stream-HH7): shlex.quote the heredoc
            # redirect target.
            _run_command(
                ["/bin/sh", "-c", f"cat <<'EOF' > {shlex.quote(str(conffile))}\n{config_payload}EOF"],
                container=container,
                timeout=5,
            )
        else:
            with open(conffile, "w") as fh:
                fh.write("\n".join(config_lines) + "\n")
    except Exception as exc:
        logger.error("[DHCP] Failed to write dnsmasq config %s: %s", conffile, exc)
        # v0.5.217 (audit fix F): mark as Failed before returning.
        _update_device_db(
            device_db,
            device_id,
            {
                "dhcp_mode": "server",
                "dhcp_state": "Failed",
                "dhcp_running": False,
                "dhcp_last_error": f"Config write failed: {exc}",  # v0.5.222
                "last_dhcp_check": datetime.now(timezone.utc).isoformat(),
            },
        )
        return {"success": False, "error": str(exc)}

    try:
        if container:
            pid_read = _run_command(
                ["/bin/sh", "-c", f"if [ -f {shlex.quote(str(pidfile))} ]; then cat {shlex.quote(str(pidfile))}; fi"],
                container=container,
                timeout=5,
            ).stdout.strip()
            if pid_read:
                _run_command(["kill", pid_read], timeout=5, container=container)
        else:
            if os.path.exists(pidfile):
                with open(pidfile, "r") as fh:
                    pid = fh.read().strip()
                    if pid:
                        _run_command(["kill", pid], timeout=5)
    except Exception as exc:
        logger.debug("[DHCP] Failed to stop existing dnsmasq: %s", exc)

    # v0.5.232: launch dnsmasq inside the device's VRF so bind() can
    # find the pool's server IP on a VRF-scoped interface. Pre-fix,
    # a VRF-scoped vlan interface (vlan<N>@base master vrf-<id>) has
    # its IPv4 addresses globally visible via `ip addr show`, but a
    # bind() call from a process running in the default VRF context
    # returns EADDRNOTAVAIL ("Address not available") because the
    # kernel searches only the default routing table for the source
    # IP. Wrapping dnsmasq in `ip vrf exec <vrf>` puts the process
    # in the VRF's context so bind() succeeds. When the device has
    # no VRF (rare — older devices without VRF isolation), skip the
    # wrapper and launch dnsmasq directly.
    _dnsmasq_vrf = _resolve_device_vrf(device_id)
    if _dnsmasq_vrf:
        cmd = ["ip", "vrf", "exec", _dnsmasq_vrf,
               "dnsmasq", f"--conf-file={conffile}"]
        logger.info(
            "[DHCP] Launching dnsmasq inside VRF %s for device %s",
            _dnsmasq_vrf, device_id,
        )
    else:
        cmd = ["dnsmasq", f"--conf-file={conffile}"]
    try:
        result = _run_command(cmd, timeout=10, container=container)
        if result.returncode != 0:
            logger.error("[DHCP] dnsmasq failed: %s", result.stderr)
            # v0.5.217 (audit fix F): mark as Failed before returning.
            stderr_short = (result.stderr or "").strip()[:400]
            _update_device_db(
                device_db,
                device_id,
                {
                    "dhcp_mode": "server",
                    "dhcp_state": "Failed",
                    "dhcp_running": False,
                    "dhcp_last_error": f"dnsmasq: {stderr_short}",  # v0.5.222
                    "last_dhcp_check": datetime.now(timezone.utc).isoformat(),
                },
            )
            return {"success": False, "error": result.stderr.strip()}
    except Exception as exc:
        logger.error("[DHCP] dnsmasq launch error: %s", exc)
        # v0.5.217 (audit fix F): mark as Failed before returning.
        _update_device_db(
            device_db,
            device_id,
            {
                "dhcp_mode": "server",
                "dhcp_state": "Failed",
                "dhcp_running": False,
                "dhcp_last_error": f"dnsmasq launch: {exc}",  # v0.5.222
                "last_dhcp_check": datetime.now(timezone.utc).isoformat(),
            },
        )
        return {"success": False, "error": str(exc)}

    pool_networks_unique = []
    route_networks = []
    gateway_routes = []

    if ipv4_enabled:
        pool_networks = _collect_pool_networks(pool_start, pool_end, additional_pools)
        pool_seen = set()
        for net in pool_networks or []:
            if not net:
                continue
            key = str(net)
            if key in pool_seen:
                continue
            pool_seen.add(key)
            pool_networks_unique.append(net)

        gateway_routes = _collect_gateway_routes(dhcp_config, additional_pools)
        route_seen = set()
        for net in (pool_networks_unique + gateway_routes):
            if not net:
                continue
            key = str(net)
            if key in route_seen:
                continue
            route_seen.add(key)
            route_networks.append(net)

        # v0.5.218 (audit fix L): resolve the device's VRF once,
        # then mirror every server-mode ``ip route replace`` into
        # the VRF table. Legacy no-VRF deployments get vrf_name=None
        # and behave exactly as pre-fix.
        vrf_name = _resolve_device_vrf(device_id)

        if gateway_routes:
            if gateway and interface:
                try:
                    host_route_cmd = ["ip", "route", "replace", f"{gateway}/32", "dev", interface]
                    _run_command(host_route_cmd, timeout=5, container=container)
                    logger.debug("[DHCP] Added host route to gateway %s on %s", gateway, interface)
                except Exception as gateway_route_exc:
                    logger.debug(
                        "[DHCP] Could not add host route to gateway (may already exist): %s",
                        gateway_route_exc,
                    )
                # v0.5.218: mirror the gateway /32 into the VRF too.
                if vrf_name:
                    try:
                        vrf_host_cmd = ["ip", "route", "replace", f"{gateway}/32",
                                        "dev", interface, "vrf", vrf_name]
                        _run_command(vrf_host_cmd, timeout=5, container=container)
                        logger.debug(
                            "[DHCP VRF] Added host route to gateway %s on %s in vrf %s",
                            gateway, interface, vrf_name,
                        )
                    except Exception as vrf_host_exc:
                        logger.debug(
                            "[DHCP VRF] Could not add host route to gateway in vrf (may already exist): %s",
                            vrf_host_exc,
                        )

            # v0.5.245: in relay mode, all pool-adjacent routes
            # (both gateway_routes and pool_networks_unique below)
            # must use the RELAY's IP on the server segment as
            # next-hop — the pool's `gateway` field is the CLIENT's
            # gateway (e.g. 192.168.30.1 = the switch's irb.30),
            # which isn't ARPable from the server's interface. Pre-
            # fix, `192.168.30.0/24 via 192.168.30.1 dev vlan10`
            # got installed → ARP for the unreachable next-hop →
            # dnsmasq's OFFER got dropped silently.
            _route_next_hop = relay_return_hop or gateway
            for net in gateway_routes:
                _add_route_and_vrf_copy(
                    str(net), gateway=_route_next_hop, interface=interface or "",
                    family="ipv4", vrf_name=vrf_name, container=container,
                    log_prefix="[DHCP]", label="gateway route",
                )

        if (relay_return_hop or gateway) and pool_networks_unique:
            _pool_next_hop = relay_return_hop or gateway
            for net in pool_networks_unique:
                _add_route_and_vrf_copy(
                    str(net), gateway=_pool_next_hop, interface=interface or "",
                    family="ipv4", vrf_name=vrf_name, container=container,
                    log_prefix="[DHCP]", label="static route",
                )

    ipv6_subnets = []
    if ipv6_enabled:
        if ipv6_pool_start and ipv6_prefix:
            try:
                ipv6_network = str(ipaddress.IPv6Interface(f"{ipv6_pool_start}/{ipv6_prefix}").network)
                ipv6_subnets.append(ipv6_network)
            except Exception as exc:
                logger.debug(
                    "[DHCP] Failed to derive IPv6 subnet for %s/%s: %s",
                    ipv6_pool_start,
                    ipv6_prefix,
                    exc,
                )

        # v0.5.218 (audit fix L): IPv6 side of the VRF-scope mirror.
        # ipv6_vrf_name reuses the ipv4 vrf_name if we already
        # resolved one; otherwise resolves it now (the ipv4 branch
        # is skipped when ipv4 is disabled).
        try:
            _local_vrf_name = vrf_name  # noqa: F821 (defined in ipv4 branch)
        except NameError:
            _local_vrf_name = _resolve_device_vrf(device_id)

        if ipv6_gateway_routes:
            for route in ipv6_gateway_routes:
                _add_route_and_vrf_copy(
                    route, gateway=ipv6_gateway or "",
                    interface=interface or "",
                    family="ipv6", vrf_name=_local_vrf_name,
                    container=container,
                    log_prefix="[DHCP]", label="IPv6 gateway route",
                )

        if ipv6_gateway and ipv6_subnets:
            for subnet in ipv6_subnets:
                _add_route_and_vrf_copy(
                    subnet, gateway=ipv6_gateway,
                    interface=interface or "",
                    family="ipv6", vrf_name=_local_vrf_name,
                    container=container,
                    log_prefix="[DHCP]", label="IPv6 static route",
                )

    try:
        config_for_db = dict(dhcp_config)
        if pool_start and pool_end:
            config_for_db.setdefault("pool_range", f"{pool_start}-{pool_end}")
        if pool_networks_unique:
            config_for_db["pool_networks"] = [str(net) for net in pool_networks_unique]
        if gateway_routes:
            config_for_db["gateway_route_normalized"] = [str(net) for net in gateway_routes]
        if dhcp_config.get("pool_name"):
            config_for_db["pool_name"] = dhcp_config.get("pool_name")
        if dhcp_config.get("pool_names"):
            config_for_db["pool_names"] = dhcp_config.get("pool_names")
        config_for_db["ipv4_enabled"] = ipv4_enabled
        config_for_db["ipv6_enabled"] = ipv6_enabled
        if ipv6_enabled:
            if ipv6_pool_start and ipv6_pool_end:
                config_for_db["ipv6_pool_start"] = ipv6_pool_start
                config_for_db["ipv6_pool_end"] = ipv6_pool_end
                config_for_db["ipv6_pool_range"] = f"{ipv6_pool_start}-{ipv6_pool_end}"
            if ipv6_prefix:
                config_for_db["ipv6_prefix"] = ipv6_prefix
            if ipv6_server_ip:
                config_for_db["ipv6_server_ip"] = ipv6_server_ip
            if ipv6_gateway:
                config_for_db["ipv6_gateway"] = ipv6_gateway
            if ipv6_gateway_routes:
                config_for_db["ipv6_gateway_route_normalized"] = ipv6_gateway_routes
            config_for_db["ipv6_lease_time"] = ipv6_lease_seconds
        _update_device_db(
            device_db,
            device_id,
            {
                "dhcp_config": config_for_db,
            },
        )
    except Exception as exc:
        logger.debug("[DHCP] Unable to persist DHCP pool metadata for %s: %s", device_id, exc)

    lease_subnet = ""
    lease_sources = [str(net) for net in route_networks] or []
    if config_for_db.get("pool_networks"):
        lease_sources.extend(config_for_db.get("pool_networks", []))
    if ipv6_subnets:
        lease_sources.extend(ipv6_subnets)
    elif ipv6_enabled and config_for_db.get("ipv6_pool_range"):
        lease_sources.append(config_for_db["ipv6_pool_range"])
    if lease_sources:
        seen_subnets = []
        seen_keys = set()
        for subnet in lease_sources:
            if subnet in seen_keys:
                continue
            seen_keys.add(subnet)
            seen_subnets.append(subnet)
        lease_subnet = ", ".join(seen_subnets)

    _update_device_db(
        device_db,
        device_id,
        {
            "dhcp_mode": "server",
            "dhcp_state": "Server Running",
            "dhcp_running": True,
            "dhcp_last_error": "",  # v0.5.222: clear on success
            "dhcp_lease_ip": "",
            "dhcp_lease_mask": "",
            "dhcp_lease_gateway": gateway if ipv4_enabled else ipv6_gateway,
            "dhcp_lease_server": "",
            "dhcp_lease_expires": None,
            "dhcp_lease_subnet": lease_subnet,
            # v0.5.302 (IPv6 DHCP): mirror v4 blanking. Server rows
            # never carry a lease themselves — those fields are the
            # CLIENT-side surface. Blank them here so an operator
            # who flips a device from client → server doesn't see
            # a stale IPv6 lease sticking around in the UI.
            "dhcp_lease_ip6": "",
            "dhcp_lease_prefix6": "",
            "dhcp_lease_gateway6": ipv6_gateway if ipv6_enabled else "",
            "last_dhcp_check": datetime.now(timezone.utc).isoformat(),
        },
    )
    return {"success": True}


def stop_dhcp_server(device_db, device_id: str, interface: str, container=None) -> Dict:
    """Stop dnsmasq instance bound to interface."""
    # v0.5.217 (audit fix D): collect per-step failures instead of
    # returning {"success": True} unconditionally. Individual sub-
    # steps (kill dnsmasq PID, rm conf, del IPv4/IPv6 routes,
    # remove IPv6 address) previously swallowed exceptions at debug
    # level and the function still reported success, so callers
    # (stop_dhcp_services, /api/device/remove) recorded "cleanup OK"
    # while the container held stale routes and dnsmasq kept its
    # config file. Track everything that failed and return it.
    failures: List[str] = []

    # v0.5.221: normalize display form vlan200@ens2f0np0 → vlan200.
    interface = _normalize_iface_name(interface)
    # v0.5.280 (DHCP-K2): drop this interface from the periodic
    # gratuitous-ARP registry so the background refresher stops
    # re-arping the anchor IP once the DHCP server is stopped.
    _unregister_anchor_arp_refresh(interface)
    pidfile = os.path.join(DNSMASQ_PID_DIR, f"dnsmasq-{interface}.pid")
    conffile = os.path.join(DNSMASQ_CONF_DIR, f"ostg-{interface}.conf")
    gateway = ""
    networks = None
    extra_routes = None
    ipv6_gateway = ""
    ipv6_gateway_routes = []
    ipv6_server_ip = ""
    ipv6_prefix = ""
    ipv6_subnets = []
    # v0.5.229 (audit U server-2): pre-initialize `device` / `dhcp_cfg`
    # so the downstream `interface_from_cfg = ...if device else...`
    # at ~line 2324 doesn't NameError when the DB lookup raises
    # (transient sqlite lock, corrupt row) — pre-fix that inverse
    # crash aborted the entire stop path before removing routes or
    # the IPv6 anchor, the exact leak audit fix D was supposed to
    # close.
    device = None
    dhcp_cfg: Dict = {}
    try:
        device = device_db.get_device(device_id) if device_db else None
        if device:
            dhcp_cfg = device.get("dhcp_config") or {}
            if isinstance(dhcp_cfg, str):
                try:
                    dhcp_cfg = json.loads(dhcp_cfg) if dhcp_cfg else {}
                except Exception:
                    dhcp_cfg = {}
            gateway = dhcp_cfg.get("gateway", "")
            
            # Try to get routes from stored metadata first (before pools were cleared)
            stored_pool_networks = dhcp_cfg.get("pool_networks") or []
            stored_gateway_routes = dhcp_cfg.get("gateway_route_normalized") or []
            
            # If stored metadata exists, use it
            if stored_pool_networks or stored_gateway_routes:
                networks = []
                for net_str in stored_pool_networks:
                    try:
                        from ipaddress import IPv4Network
                        networks.append(IPv4Network(net_str))
                    except Exception:
                        pass
                for net_str in stored_gateway_routes:
                    try:
                        from ipaddress import IPv4Network
                        net = IPv4Network(net_str)
                        if net not in networks:
                            networks.append(net)
                    except Exception:
                        pass
            ipv6_gateway = str(dhcp_cfg.get("ipv6_gateway") or "")
            ipv6_server_ip = str(dhcp_cfg.get("ipv6_server_ip") or dhcp_cfg.get("ipv6_server") or "")
            ipv6_prefix = str(
                dhcp_cfg.get("ipv6_prefix")
                or dhcp_cfg.get("ipv6_prefix_length")
                or dhcp_cfg.get("ipv6_prefix_len")
                or ""
            )

            if not (stored_pool_networks or stored_gateway_routes):
                # Fallback to deriving from current config
                additional_pools = _normalize_additional_pools(dhcp_cfg.get("additional_pools"))
                networks = _collect_pool_networks(
                    dhcp_cfg.get("pool_start"), dhcp_cfg.get("pool_end"), additional_pools
                ) or []
                extra_routes = _collect_gateway_routes(dhcp_cfg, additional_pools)
                if extra_routes:
                    existing = {str(net) for net in networks}
                    for extra in extra_routes:
                        if str(extra) not in existing:
                            networks.append(extra)

            if _truthy(dhcp_cfg.get("ipv6_enabled")):
                start_v6 = str(
                    dhcp_cfg.get("ipv6_pool_start")
                    or dhcp_cfg.get("pool_start_v6")
                    or ""
                ).strip()
                if start_v6 and ipv6_prefix:
                    try:
                        ipv6_network = str(ipaddress.IPv6Interface(f"{start_v6}/{ipv6_prefix}").network)
                        ipv6_subnets.append(ipv6_network)
                    except Exception as exc:
                        logger.debug(
                            "[DHCP] Failed to derive IPv6 subnet for cleanup %s/%s: %s",
                            start_v6,
                            ipv6_prefix,
                            exc,
                        )
                routes_v6 = (
                    dhcp_cfg.get("ipv6_gateway_route_normalized")
                    or dhcp_cfg.get("ipv6_gateway_route")
                    or dhcp_cfg.get("ipv6_gateway_routes")
                    or []
                )
                if isinstance(routes_v6, str):
                    ipv6_gateway_routes = [
                        token.strip()
                        for token in routes_v6.replace(";", ",").split(",")
                        if token and token.strip()
                    ]
                elif isinstance(routes_v6, (list, tuple, set)):
                    ipv6_gateway_routes = [str(token).strip() for token in routes_v6 if str(token).strip()]
                elif routes_v6:
                    route_token = str(routes_v6).strip()
                    if route_token:
                        ipv6_gateway_routes = [route_token]
    except Exception as exc:
        logger.debug("[DHCP] Failed to derive routes for cleanup: %s", exc)
    try:
        if container:
            # Try to kill dnsmasq by PID file first
            pid_read = _run_command(
                ["/bin/sh", "-c", f"if [ -f {shlex.quote(str(pidfile))} ]; then cat {shlex.quote(str(pidfile))}; fi"],
                container=container,
                timeout=5,
            ).stdout.strip()
            if pid_read:
                _run_command(["kill", pid_read], timeout=5, container=container)
            # v0.5.236 (audit P2): anchor the interface match. Pre-fix
            # `pkill -f 'dnsmasq.*{interface}'` with interface="vlan1"
            # matched processes with `ostg-vlan10.conf` in their argv
            # (dnsmasq for vlan10) — same substring-collision class
            # v0.5.218 fix M closed for _is_dhclient_running, never
            # applied to server stop. Use argv-token match on the
            # conffile path (unique per interface) as the primary,
            # and only fall back to a word-boundary interface match.
            import re as _re
            _iface_re = _re.escape(interface)
            # Match `--conf-file=/etc/dnsmasq.d/ostg-<iface>.conf`
            # OR a whole-word interface token like `interface=vlan1`
            # (the vlan10 case: \b vlan1 \b won't match vlan10).
            _pat = f"(ostg-{_iface_re}\\.conf|=\\s*{_iface_re}(\\s|$)|\\b{_iface_re}\\b)"
            _run_command(
                ["/bin/sh", "-c",
                 f"pgrep -af '^dnsmasq|/dnsmasq ' 2>/dev/null | "
                 f"grep -E '{_pat}' | awk '{{print $1}}' | "
                 f"xargs -r kill 2>/dev/null || true"],
                container=container,
                timeout=5,
            )
        else:
            if os.path.exists(pidfile):
                with open(pidfile, "r") as fh:
                    pid = fh.read().strip()
                    if pid:
                        _run_command(["kill", pid], timeout=5)
    except Exception as exc:
        # v0.5.217 (audit fix D): upgrade debug->warning + record.
        logger.warning("[DHCP] Failed to stop dnsmasq: %s", exc)
        failures.append(f"stop dnsmasq: {exc}")
    try:
        if container:
            # Remove config file
            _run_command(["rm", "-f", conffile], container=container, timeout=5)
            # Also remove from dnsmasq.d directory if it exists there
            _run_command(
                ["/bin/sh", "-c", f"rm -f /etc/dnsmasq.d/ostg-{shlex.quote(str(interface))}.conf || true"],
                container=container,
                timeout=5,
            )
        else:
            if os.path.exists(conffile):
                os.remove(conffile)
    except Exception as exc:
        # v0.5.217 (audit fix D): upgrade debug->warning + record.
        logger.warning("[DHCP] Failed to remove dnsmasq config: %s", exc)
        failures.append(f"remove dnsmasq config: {exc}")

    from utils.frr_docker import is_the_servers
    if is_the_servers(interface, device_id):
        # Its address or its network can be one of those below.
        logger.error(
            "[DHCP] %s keeps its addresses and routes: the server is "
            "reached over it", interface,
        )
        networks, ipv6_gateway_routes, ipv6_subnets = None, [], []
        ipv6_server_ip, dhcp_cfg = "", {}

    # v0.5.219 (audit fix C1): resolve the device's VRF once so the
    # route removals below can also clean up the VRF-scoped mirror
    # copies that ``_add_route_and_vrf_copy`` installed in v0.5.218.
    # Pre-fix, ``stop_dhcp_server`` only touched the main table, so
    # every VRF-scoped route leaked past Stop / Remove.
    vrf_name = _resolve_device_vrf(device_id)
    interface_from_cfg = own_name(dhcp_cfg.get("interface") or interface, device) if device else interface

    # Remove IPv4 routes from container (regardless of gateway, since gateway_routes may not have gateway)
    if networks and container:
        for net in networks:
            failures.extend(
                _remove_route_and_vrf_copy(
                    str(net),
                    gateway=gateway,
                    interface=interface_from_cfg or "",
                    family="ipv4",
                    vrf_name=vrf_name,
                    container=container,
                    log_prefix="[DHCP]",
                    label="static route",
                )
            )

    if container and ipv6_gateway_routes:
        for route in ipv6_gateway_routes:
            failures.extend(
                _remove_route_and_vrf_copy(
                    route,
                    gateway=ipv6_gateway,
                    interface=interface_from_cfg or "",
                    family="ipv6",
                    vrf_name=vrf_name,
                    container=container,
                    log_prefix="[DHCP]",
                    label="IPv6 gateway route",
                )
            )

    if container and ipv6_gateway and ipv6_subnets:
        for subnet in ipv6_subnets:
            failures.extend(
                _remove_route_and_vrf_copy(
                    subnet,
                    gateway=ipv6_gateway,
                    interface=interface_from_cfg or "",
                    family="ipv6",
                    vrf_name=vrf_name,
                    container=container,
                    log_prefix="[DHCP]",
                    label="IPv6 static route",
                )
            )

    if ipv6_server_ip and ipv6_prefix:
        _remove_ipv6_address(interface, ipv6_server_ip, ipv6_prefix, container=container)

    # v0.5.351 (audit stop-server-v6-anchor-sweep-missing): v6
    # mirror of v0.5.239's v4 anchor sweep above. Rotating a
    # server's `ipv6_server_ip` / `ipv6_prefix` (e.g. operator
    # attaches a v6 pool with a different /64 than the previous
    # one) leaves the OLD /64 anchor stuck on the iface — the
    # single `_remove_ipv6_address(ipv6_server_ip, ipv6_prefix)`
    # above only removes the CURRENT config's server IP, not the
    # historical one. Collect v6 anchor candidates from EVERY key
    # the config might carry them under (`ipv6_server_ip`, first
    # host of `ipv6_pool_start/ipv6_prefix`, first host of
    # `pool6_start/prefix6`), then intersect against the iface's
    # current v6 assignments. Same safety net as v4: never blindly
    # remove a v6 address we didn't add.
    try:
        _v6_candidates = set()
        if ipv6_server_ip and ipv6_prefix:
            _v6_candidates.add((ipv6_server_ip, str(ipv6_prefix)))
        # First host of each pool subnet (netgen's server-IP
        # auto-derive from v0.5.230 picks this if no explicit
        # ipv6_server_ip). Iterate both key spellings so a
        # config edited between v0.5.344 (ipv6_pool_start) and
        # legacy (pool6_start) still catches the anchor.
        for _start_key, _pfx_key in (
            ("ipv6_pool_start", "ipv6_prefix"),
            ("pool6_start", "prefix6"),
        ):
            _pool_start = str(dhcp_cfg.get(_start_key) or "").strip()
            _pool_pfx = str(dhcp_cfg.get(_pfx_key) or "").strip()
            if not _pool_start or not _pool_pfx:
                continue
            try:
                _net = ipaddress.IPv6Network(
                    f"{_pool_start}/{_pool_pfx}", strict=False,
                )
                # v0.5.357 (audit v6-hosts-generator-explosion):
                # replace `list(_net.hosts())` with direct arithmetic.
                # A /64 pool hangs the process for practical
                # eternity under `list(hosts())`. See the twin fix
                # in `_collect_ipv6_anchor_candidates::_add_first_host`.
                if _net.prefixlen >= 127:
                    _first = _net.network_address
                else:
                    _first = _net.network_address + 1
                _v6_candidates.add((str(_first), _pool_pfx))
            except (ipaddress.AddressValueError, ValueError):
                continue
        if _v6_candidates:
            _v6_removed = _remove_matching_ipv6_anchors(
                interface, _v6_candidates, container=container,
            )
            if _v6_removed:
                logger.info(
                    "[DHCP] v0.5.351 stop_dhcp_server: swept "
                    "v6 anchor(s) %s off %s",
                    ", ".join(_v6_removed), interface,
                )
            # v0.5.352 (audit stop-server-v6-parent-nic-sweep): mirror
            # v0.5.287 Fix B on the v4 side. A pre-v0.5.335 apply (or
            # a hand-set anchor) may have landed the v6 pool-subnet
            # address on the PARENT NIC (e.g. ens2f0np0) instead of
            # the subif (vlan10). The v0.5.351 sweep above only
            # touches the subif — leaving the parent-NIC ghost alive
            # to break the next apply's DAD. Same intersection gate
            # keeps this safe: only removes addresses that both match
            # a candidate AND currently exist on the parent.
            _parent6 = _iface_parent(interface, container=container)
            if _parent6 and not is_the_servers(_parent6):
                _parent6_removed = _remove_matching_ipv6_anchors(
                    _parent6, _v6_candidates, container=container,
                )
                if _parent6_removed:
                    logger.info(
                        "[DHCP] v0.5.352 cleaned leaked v6 anchor(s) "
                        "%s off parent NIC %s (subif was %s) — "
                        "pre-v0.5.335 anchor drift",
                        ", ".join(_parent6_removed), _parent6, interface,
                    )
    except Exception as _v6_sweep_exc:
        logger.debug(
            "[DHCP] v0.5.351/v0.5.352 v6 anchor sweep raised for %s: "
            "%s (non-fatal)", interface, _v6_sweep_exc,
        )

    # v0.5.235 (audit U1): remove the IPv4 anchor that
    # _ensure_ipv4_address added at start. Pre-fix, only the IPv6
    # side had a paired remove — rotating pools accumulated stale
    # /24 addresses on the interface (operator on 2026-08-31 saw
    # vlan10 carrying 192.168.30.1/24 AND 172.16.30.2/24 both
    # after a 172.16.30 pool replaced a 192.168.30 pool).
    #
    # v0.5.239 (audit U-teardown-2): expand the anchor source list.
    # Pre-fix, this only read `pool_networks`. If a prior Detach
    # cleared pool_networks but the DHCP daemon (or a preceding
    # attach) had already assigned an anchor IP, stop couldn't
    # find the anchor and it leaked past device Remove — operator
    # on 2026-08-31 saw vlan10 STILL carrying 192.168.30.1/24
    # AFTER the DHCP server device was fully removed. Now also
    # derive candidate anchors from `additional_pools`,
    # `pool_start/pool_end`, the primary/additional pools'
    # gateway fields, and then intersect against the interface's
    # CURRENT IPv4 addresses so we only touch what actually
    # lives on the wire (never blindly ip addr del a mask we
    # didn't add). The intersection gate is the safety net — an
    # IP not there is a no-op, an IP that's there but outside
    # every candidate stays put.
    try:
        _candidate_anchors = _collect_ipv4_anchor_candidates(dhcp_cfg)
        _remove_matching_ipv4_anchors(
            interface, _candidate_anchors, container=container,
        )
        # v0.5.287 (audit anchor-gateway-collision, fix B): also
        # sweep the parent NIC. A prior no-VLAN device (or the
        # pre-v0.5.287 server_ip==gateway bug) may have placed the
        # anchor on ``ens2f0np0`` even though the CURRENT config
        # names ``vlan10``. Cleanup previously only touched the
        # subif; the parent-NIC anchor leaked and later broke
        # every ARP path on that subnet (kernel routed replies
        # via the parent's connected route out untagged, switch
        # trunk dropped them as untagged garbage). Operator hit
        # this on srv06 2026-09-07 — 172.16.30.1/24 sat on
        # ens2f0np0 across 16+ ships because no code path ever
        # cleaned it up. The intersection gate in
        # _remove_matching_ipv4_anchors keeps this safe: we ONLY
        # delete addresses that both (a) match a candidate and
        # (b) currently exist on the parent — an unrelated IP on
        # the parent (management, etc.) is not a candidate and
        # stays put.
        _parent = _iface_parent(interface, container=container)
        if _parent and not is_the_servers(_parent):
            _parent_removed = _remove_matching_ipv4_anchors(
                _parent, _candidate_anchors, container=container,
            )
            if _parent_removed:
                logger.info(
                    "[DHCP] Cleaned leaked anchor(s) %s off parent NIC "
                    "%s (subif was %s) — pre-v0.5.287 anchor drift.",
                    ", ".join(_parent_removed), _parent, interface,
                )
    except Exception as _cleanup_exc:
        logger.debug(
            "[DHCP] Failed IPv4 anchor cleanup on stop for %s: %s",
            device_id, _cleanup_exc,
        )

    # v0.5.359 (audit stop-server-lease-field-clear, D7 + D8):
    # extend the Stopped DB write to blank ALL v4 and v6 lease
    # fields (parity with stop_dhcp_client at :3893) AND clear
    # dhcp_last_error on success. Pre-fix, only three fields were
    # written; a subsequent Apply that succeeded on the wire but
    # left a stale dhcp_last_error from a prior failed cycle read
    # as "Failed" in the UI even though the live lease was present
    # — observed on srv06 device7 2026-09-19 after v0.5.358 verify.
    # Mode-flip server → client also inherited stale v6 lease
    # fields from the previous v6 server role.
    _stop_payload = {
        "dhcp_state": "Stopped",
        "dhcp_running": False,
        # v4 lease fields (parity with stop_dhcp_client).
        "dhcp_lease_ip": "",
        "dhcp_lease_mask": "",
        "dhcp_lease_gateway": "",
        "dhcp_lease_server": "",
        "dhcp_lease_expires": None,
        "dhcp_lease_subnet": "",
        # v6 lease fields (parity with stop_dhcp_client + v0.5.302).
        "dhcp_lease_ip6": "",
        "dhcp_lease_prefix6": "",
        "dhcp_lease_gateway6": "",
        "last_dhcp_check": datetime.now(timezone.utc).isoformat(),
    }
    # v0.5.359 D8: on success, clear dhcp_last_error so a
    # subsequent Apply doesn't inherit a stale failure message. On
    # partial failure, SET it to the aggregated failure summary so
    # the operator sees why the stop wasn't clean — that message is
    # what the caller writes below via the `failures` return.
    if not failures:
        _stop_payload["dhcp_last_error"] = ""
    else:
        _stop_payload["dhcp_last_error"] = "; ".join(failures)
    _update_device_db(device_db, device_id, _stop_payload)
    # v0.5.217 (audit fix D): surface aggregated failures instead of
    # blanket success. Callers previously had no way to know that
    # dnsmasq is still running or that a route is still installed.
    if failures:
        return {
            "success": False,
            "error": "; ".join(failures),
            "failures": failures,
        }
    return {"success": True}


def stop_dhcp_services(
    device_db,
    device_id: str,
    interface: str,
    dhcp_mode: str,
    remove_container: bool = False,
) -> Dict:
    """Stop DHCP services based on mode."""
    container = _get_dhcp_container(device_id, mode=dhcp_mode)
    result: Dict[str, Optional[str]]
    if dhcp_mode == "server":
        result = stop_dhcp_server(device_db, device_id, interface, container=container)
    elif dhcp_mode == "client":
        _end_client_beside_frr(device_id, _normalize_iface_name(interface))
        result = stop_dhcp_client(device_db, device_id, interface, container=container)
    else:
        result = {"success": False, "error": f"Unsupported DHCP mode '{dhcp_mode}'"}

    # Stop container after services have been halted
    if container:
        _stop_dhcp_container(device_id, mode=dhcp_mode, remove=remove_container)
    elif remove_container:
        _stop_dhcp_container(device_id, mode=dhcp_mode, remove=True)

    # v0.5.217 (audit fix G): whenever an explicit stop reaches this
    # entry point, stamp dhcp_manual_override=True so the DHCP
    # monitor doesn't turn around on its next tick and restart the
    # service the operator just asked us to stop. Mirrors the
    # BGP/OSPF/ISIS manual_override pattern. The override auto-
    # expires after 120 s inside the monitor (see
    # utils/dhcp_monitor.py) or the moment the monitor observes a
    # successful "Leased" state after taking over.
    _update_device_db(
        device_db,
        device_id,
        {
            "dhcp_manual_override": True,
            "dhcp_manual_override_time": datetime.now(timezone.utc).isoformat(),
        },
    )

    return result


# v0.5.243 (audit U ensure-race): per-device lock so DHCP monitor
# auto-restart and API-driven restart/apply can't race on
# ensure_dhcp_services. Symptom without this: both callers ran
# stop → sweep → start concurrently, ending up with two dhclients
# bound to the same interface's raw AF_PACKET socket. bind() succeeded
# on both (SO_REUSEADDR-like semantics on packet sockets) but only
# one could actually send — tcpdump saw ZERO DHCPDISCOVER on vlan30
# despite two dhclients running. Serializing ensure_dhcp_services
# per device pushes the monitor's tick to wait for the API restart
# to finish before doing its own restart.
_ENSURE_LOCKS: Dict[str, threading.Lock] = {}
_ENSURE_LOCKS_GUARD = threading.Lock()


def _get_ensure_lock(device_id: str) -> threading.Lock:
    """Return the per-device lock for ensure_dhcp_services calls."""
    with _ENSURE_LOCKS_GUARD:
        lock = _ENSURE_LOCKS.get(device_id)
        if lock is None:
            lock = threading.Lock()
            _ENSURE_LOCKS[device_id] = lock
        return lock


def being_set_up(device_id: str) -> bool:
    """Whether ensure_dhcp_services() works on this device at the moment"""
    return _get_ensure_lock(device_id).locked()


def ensure_dhcp_services(
    device_db,
    device_id: str,
    interface: str,
    dhcp_config: Optional[Dict],
    container=None,
    force_client_restart: bool = False,
) -> Dict:
    """Ensure DHCP services (client/server) are running as requested.

    Note: DHCP always runs in a container of its own, never in the one that is
    passed (the device's FRR container). A device can have both:
    - FRR container for routing protocols (BGP, OSPF, ISIS)
    - Separate DHCP container, where Stop, the monitor and the status look
    """
    if not dhcp_config:
        return {"success": False, "error": "No DHCP configuration provided"}
    # v0.5.243 (audit U ensure-race): acquire the per-device lock for
    # the entire stop→sweep→start critical section. Non-blocking
    # first attempt so we can log a helpful skip; if that fails, we
    # block with a bounded timeout so the second caller doesn't just
    # duplicate the work the first one is already doing.
    _lock = _get_ensure_lock(device_id) if device_id else None
    _acquired = False
    if _lock is not None:
        _acquired = _lock.acquire(blocking=False)
        if not _acquired:
            logger.info(
                "[DHCP] ensure_dhcp_services for %s already in flight — "
                "blocking up to 45s so this caller doesn't spawn a "
                "concurrent dhclient/dnsmasq that would fight the one "
                "the other caller is bringing up.",
                device_id,
            )
            _acquired = _lock.acquire(timeout=45)
            if not _acquired:
                logger.warning(
                    "[DHCP] ensure_dhcp_services for %s: 45s wait "
                    "expired, giving up to avoid a runaway retry loop. "
                    "Another caller is still working on this device.",
                    device_id,
                )
                return {
                    "success": False,
                    "error": (
                        "ensure_dhcp_services is already in flight for "
                        "this device (waited 45s). Try again shortly."
                    ),
                }
    try:
        return _ensure_dhcp_services_locked(
            device_db, device_id, interface, dhcp_config,
            container=container, force_client_restart=force_client_restart,
        )
    finally:
        if _acquired and _lock is not None:
            try:
                _lock.release()
            except RuntimeError:
                pass


def _ensure_dhcp_services_locked(
    device_db,
    device_id: str,
    interface: str,
    dhcp_config: Optional[Dict],
    container=None,
    force_client_restart: bool = False,
) -> Dict:
    """v0.5.243: the actual ensure body. Extracted so the lock
    wrapper in `ensure_dhcp_services` doesn't have to re-implement
    every existing branch. Behavior is IDENTICAL to the pre-v0.5.243
    `ensure_dhcp_services` — just now guaranteed to run at most
    once per device at a time."""
    if not dhcp_config:
        return {"success": False, "error": "No DHCP configuration provided"}
    mode = (dhcp_config.get("mode") or "").lower()

    # Every way to start DHCP ends here. A client takes the addresses off
    # the interface, a server replaces the routes to its pools.
    from utils.frr_docker import is_the_servers
    _drop_unmarked_client_route(device_db, device_id, _normalize_iface_name(interface))
    if is_the_servers(_normalize_iface_name(interface), device_id):
        error_msg = (f"the server itself is reached over {interface}, so no "
                     f"DHCP {mode} runs there")
        logger.error(f"[DHCP] {device_id}: {error_msg}")
        _update_device_db(device_db, device_id, {
            "dhcp_state": "Failed", "dhcp_running": False,
            "dhcp_last_error": error_msg})
        return {"success": False, "error": error_msg}

    # v0.5.229 (audit U server-6): stop the OTHER mode's daemons
    # before starting this mode. Pre-fix, flipping server→client
    # called start_dhcp_client but never stopped the still-running
    # dnsmasq from the previous server mode, so both daemons ended
    # up bound to the same interface and clients could get leases
    # from either. Query the stored mode; if it differs from the
    # incoming request, stop the other side first.
    try:
        _prev = device_db.get_device(device_id) if device_db else None
        _prev_mode = (
            (_prev or {}).get("dhcp_mode")
            or ((_prev or {}).get("dhcp_config") or {}).get("mode")
            or ""
        )
        _prev_mode = str(_prev_mode).lower()
        if _prev_mode and _prev_mode != mode:
            logger.info(
                "[DHCP] Mode transition on %s: %s → %s. Stopping the previous mode's daemons.",
                device_id, _prev_mode, mode,
            )
            try:
                if _prev_mode == "server":
                    stop_dhcp_server(device_db, device_id, interface,
                                     container=_ensure_dhcp_container(device_id, mode="server"))
                elif _prev_mode == "client":
                    # v0.5.350 (audit stop-client-typeerror-swallowed):
                    # pre-fix passed `dhcp_config=` — a kwarg that
                    # DOES NOT exist on `stop_dhcp_client` (signature
                    # is `(device_db, device_id, interface, container=None)`).
                    # The TypeError was silently swallowed by the
                    # outer except at ~5283-5288, so the dhclient /
                    # dhcp6c NEVER stopped and `start_dhcp_server`
                    # ran on top of a live client → the exact
                    # collision v0.5.229 audit-U-server-6 was meant
                    # to prevent. Drop the phantom kwarg.
                    stop_dhcp_client(device_db, device_id, interface,
                                     container=_ensure_dhcp_container(device_id, mode="client"))
            except Exception as _trans_exc:
                logger.warning(
                    "[DHCP] Mode-transition stop for %s (%s → %s) raised: %s "
                    "(continuing with the new-mode start regardless).",
                    device_id, _prev_mode, mode, _trans_exc,
                )
    except Exception as _prev_exc:
        logger.debug("[DHCP] Mode-transition gate: prev-mode lookup failed: %s", _prev_exc)

    report: Dict = {}

    # DHCP always gets a container of its own (don't use passed container).
    # This allows DHCP devices to have both FRR and DHCP containers.
    # Server mode
    if mode == "server":
        logger.info(f"[DHCP] Server mode detected for device {device_id}, creating separate DHCP container")
        managed_container = _ensure_dhcp_container(device_id, mode=mode, report=report)
        if managed_container is None:
            error_msg = (
                f"Failed to create/start DHCP container for server mode device {device_id}. "
                f"Please check: 1) Docker daemon is running, 2) Docker image '{DHCP_DOCKER_IMAGE}' exists, "
                f"3) Check server logs for detailed error messages."
            )
            logger.error(f"[DHCP] {error_msg}")
            return {"success": False, "error": error_msg, "container_error": report.get("reason", "")}
        logger.info(f"[DHCP] Successfully created/retrieved DHCP container {managed_container.name} for server mode device {device_id}")
        return start_dhcp_server(
            device_db,
            device_id,
            interface,
            dhcp_config,
            container=managed_container,
        )
    
    # Client mode
    if mode != "client":
        return {"success": False, "error": f"Unsupported DHCP mode '{mode}'"}
    
    # At this point, mode must be "client" (we validated above)
    # Apply ran it in the FRR container that it passes. Nobody looked for it
    # there: the monitor started a second one, and Stop left the first alone.
    managed_container = _ensure_dhcp_container(device_id, mode=mode, report=report)
    if managed_container is None:
        error_msg = (
            f"Failed to create/start DHCP container for client mode device {device_id}. "
            f"Please check: 1) Docker daemon is running, 2) Docker image '{DHCP_DOCKER_IMAGE}' exists, "
            f"3) Check server logs for detailed error messages."
        )
        logger.error(f"[DHCP] {error_msg}")
        return {"success": False, "error": error_msg, "container_error": report.get("reason", "")}
    
    _end_client_beside_frr(device_id, _normalize_iface_name(interface))

    # Client mode logic
    if not force_client_restart:
        ip_info = _parse_ipv4(interface, container=managed_container)
        if ip_info and ip_info.get("ip"):
            existing_device = device_db.get_device(device_id) if device_db else None
            existing_state = (existing_device or {}).get("dhcp_state")
            existing_ip = ((existing_device or {}).get("dhcp_lease_ip") or "").strip()
            if existing_state == "Leased" and existing_ip == ip_info.get("ip"):
                gateway = _parse_gateway(interface, container=managed_container, device_id=device_id) or ""
                lease_subnet = ""
                try:
                    ip_val = ip_info.get("ip")
                    mask_val = ip_info.get("mask")
                    if ip_val and mask_val:
                        lease_subnet = str(ipaddress.IPv4Interface(f"{ip_val}/{mask_val}").network)
                except Exception as exc:
                    logger.debug("[DHCP] Failed to derive lease subnet for %s: %s", interface, exc)
                lease_payload = {
                    "dhcp_mode": "client",
                    "dhcp_state": "Leased",
                    "dhcp_running": True,
                    "dhcp_lease_ip": ip_info.get("ip", ""),
                    "dhcp_lease_mask": ip_info.get("mask", ""),
                    "dhcp_lease_gateway": gateway,
                    "dhcp_lease_server": "",
                    "dhcp_lease_expires": None,
                    "dhcp_lease_subnet": lease_subnet,
                    "last_dhcp_check": datetime.now(timezone.utc).isoformat(),
                    "ipv4_address": f"{ip_info.get('ip')}/{ip_info.get('mask')}" if ip_info.get("ip") and ip_info.get("mask") else ip_info.get("ip", ""),
                    "ipv4_mask": ip_info.get("mask", ""),
                    "ipv4_gateway": gateway,
                }
                _update_device_db(device_db, device_id, lease_payload)
                return {"success": True, "ip": ip_info.get("ip"), "mask": ip_info.get("mask"), "gateway": gateway}
            logger.info(
                "[DHCP] Stale IPv4 address %s detected on %s for device %s; restarting dhclient",
                ip_info.get("ip"),
                interface,
                device_id,
            )
            _flush_ipv4(interface, container=managed_container)
    else:
        _flush_ipv4(interface, container=managed_container)

    return start_dhcp_client(
        device_db,
        device_id,
        interface,
        dhcp_config,
        container=managed_container,
    )

