#bgp.py#
import ipaddress
import itertools
import json
import logging
import re
import subprocess
import random
import time
import shutil
from typing import Dict, List, Any, Optional

from utils.docker_outage import docker_reason
from utils.isis import _isis_config_dict as _config_dict   # decodes any stored protocol config
from utils.vxlan import keep_the_peers

BGP_INSTANCES = {}
BGP_ROUTES = {}  # Store advertised routes per device

# Seconds until bgpd tries a neighbor again. FRR waits 120: a session whose
# first attempt came a moment before the neighbor answered, as over IPv6 on a
# new VLAN, was up two minutes later than the other one (measured: 112 s, and
# 6 s with this).
CONNECT_RETRY = 10

# v0.5.403 (audit bgp T4): monotonic route-map name counter to prevent
# collisions when two advertises land within the same second.
import itertools as _itertools
import threading as _threading
_ROUTE_MAP_COUNTER = _itertools.count(1)
_ROUTE_MAP_COUNTER_LOCK = _threading.Lock()


def _next_route_map_counter() -> int:
    """Return a globally-monotonic integer for route-map naming.
    Thread-safe. Wraps around only after 2^63 calls, so effectively
    infinite for BGP-config workloads."""
    with _ROUTE_MAP_COUNTER_LOCK:
        return next(_ROUTE_MAP_COUNTER)

# Import Docker FRR management
try:
    from .frr_docker import (
        start_frr_container, stop_frr_container,
        configure_bgp_neighbor, get_bgp_status, get_bgp_neighbors,
        cleanup_all_containers,
    )
    DOCKER_FRR_AVAILABLE = True
except ImportError as e:
    DOCKER_FRR_AVAILABLE = False
    logging.warning(f"[BGP] Docker FRR not available, falling back to system FRR: {e}")

def check_frr_availability():
    """Check if FRR and vtysh are available."""
    if not shutil.which("vtysh"):
        raise RuntimeError("vtysh command not found. Please install FRR (Free Range Routing)")
    
    try:
        # Test basic FRR connectivity
        result = subprocess.run(["vtysh", "-c", "show version"], 
                              capture_output=True, text=True, timeout=5)
        if result.returncode != 0:
            raise RuntimeError(f"FRR not responding: {result.stderr}")
        return True
    except subprocess.TimeoutExpired:
        raise RuntimeError("FRR connection timeout. Please check if FRR daemon is running")
    except FileNotFoundError:
        raise RuntimeError("vtysh command not found. Please install FRR (Free Range Routing)")

def execute_vtysh_command(device_id, vtysh_commands, timeout=10, device_name=None):
    """Execute vtysh commands inside a Docker container."""
    try:
        from utils.frr_docker import FRRDockerManager
        frr_manager = FRRDockerManager()
        
        # Get container name - prefer device_name over device_id
        if device_name:
            container_name = frr_manager._get_container_name(device_id, device_name)
        else:
            container_name = frr_manager._get_container_name(device_id)
        
        # Execute commands in container
        container = frr_manager.client.containers.get(container_name)
        
        # Wait for bgpd to be ready (retry mechanism)
        max_retries = 5
        retry_delay = 2
        bgpd_ready = False
        
        for attempt in range(max_retries):
            # Check if bgpd is running
            check_result = container.exec_run("vtysh -c 'show bgp summary'")
            check_output = check_result.output.decode('utf-8') if isinstance(check_result.output, bytes) else str(check_result.output)
            
            if check_result.exit_code == 0 or "bgpd is not running" not in check_output:
                bgpd_ready = True
                logging.info(f"[BGP] bgpd is ready in container {container_name}")
                break
            else:
                if attempt < max_retries - 1:
                    logging.info(f"[BGP] bgpd not ready yet, waiting {retry_delay}s (attempt {attempt + 1}/{max_retries})")
                    time.sleep(retry_delay)
                else:
                    logging.warning(f"[BGP] bgpd not ready after {max_retries} attempts")
        
        # After bgpd is ready, check for existing BGP configuration and remove if needed
        # This is needed because FRR containers may have pre-configured BGP from template
        if bgpd_ready:
            try:
                # Check if we're trying to configure BGP (router bgp command in vtysh_commands)
                for cmd in vtysh_commands:
                    if 'router bgp' in cmd:
                        # Extract the AS number we want to configure
                        import re
                        target_asn_match = re.search(r'router bgp (\d+)', cmd)
                        if target_asn_match:
                            target_asn = target_asn_match.group(1)
                            if " vrf " in cmd and "advertise-all-vni" in vtysh_commands:
                                _leave_evpn_to_the_vrf(container)
                            
                            # Check existing BGP configuration
                            check_result = container.exec_run("vtysh -c 'show running-config'")
                            if check_result.exit_code == 0:
                                config_output = check_result.output.decode('utf-8') if isinstance(check_result.output, bytes) else str(check_result.output)
                                
                                # One with another AS, of this VRF or of the image's
                                # template (without a VRF): FRR takes no second AS
                                vrf = re.search(r' vrf (\S+)', cmd)
                                stopped = []
                                for header, lines in _bgp_blocks(config_output):
                                    existing = _BGP_HEADER_RE.fullmatch(header)
                                    if (not existing or existing[1] == target_asn
                                            or existing[2] not in (None, vrf and vrf[1])):
                                        continue
                                    logging.info(f"[BGP] Removing '{header}' before configuring AS {target_asn}")
                                    remove_result = container.exec_run(f"vtysh -c 'configure terminal' -c 'no {header}'")
                                    if remove_result.exit_code != 0:
                                        remove_output = remove_result.output.decode('utf-8') if isinstance(remove_result.output, bytes) else str(remove_result.output)
                                        logging.warning(f"[BGP] Failed to remove '{header}': {remove_output}")
                                    keep_the_peers(container)
                                    stopped += [line.split()[1] for line in lines if re.fullmatch(
                                        r"neighbor \S+ shutdown", line.strip())]
                                # A neighbor that was stopped stays so
                                vtysh_commands = [line for command in vtysh_commands for line in (command, *(
                                    f"neighbor {ip} shutdown" for ip in stopped
                                    if command.startswith(f"neighbor {ip} remote-as ")))]
                        break  # Only need to check once
            except Exception as e:
                logging.warning(f"[BGP] Could not check/remove existing BGP config: {e}")
                # Continue anyway
        
        # Execute commands using here-doc to maintain context
        config_commands = "\n".join(vtysh_commands)
        exec_cmd = f"vtysh << 'EOF'\n{config_commands}\nEOF"
        
        logging.info(f"[BGP] Executing in container {container_name} via here-doc")
        logging.debug(f"[BGP] Commands: {vtysh_commands}")
        
        result = container.exec_run(["bash", "-c", exec_cmd])
        output_str = result.output.decode('utf-8') if isinstance(result.output, bytes) else str(result.output)

        if result.exit_code != 0:
            logging.error(f"[BGP] vtysh command failed in container: {output_str}")

            # If bgpd is not running, provide helpful error message
            if "bgpd is not running" in output_str:
                raise RuntimeError(f"bgpd daemon is not running in container {container_name}. Container may need more time to start.")
            else:
                raise RuntimeError(f"vtysh command failed: {output_str}")

        # v0.5.403 (audit bgp T2): also check for FRR error markers
        # in the output even when exit_code == 0. See _exec_vtysh_lines
        # rationale — vtysh happily exits 0 while FRR rejected an
        # individual config line with `% Unknown command` / `% Malformed`
        # / `% Same as remote-as`. Pre-fix, execute_vtysh_command's
        # callers (advertise_bgp_routes, configure_bgp_for_device)
        # reported success and the BGP session never came up.
        if _vtysh_output_has_error(output_str):
            logging.error(
                f"[BGP] vtysh exit 0 but output contained FRR error "
                f"marker in container {container_name}: {output_str[:400]}"
            )
            raise RuntimeError(f"vtysh reported error markers: {output_str[:200]}")

        return result
        
    except Exception as e:
        logging.error(f"[BGP] Error executing vtysh in container: {e}")
        raise RuntimeError(f"Failed to execute vtysh in container: {e}")

def safe_vtysh_command(cmd_list, timeout=10, device_id=None, device_name=None):
    """Safely execute vtysh commands with proper error handling."""
    try:
        # If device_id is provided and Docker FRR is available, use Docker container
        if device_id and DOCKER_FRR_AVAILABLE:
            # Extract vtysh commands from the command list
            vtysh_commands = []
            in_vtysh = False
            for cmd in cmd_list:
                if cmd == "vtysh":
                    in_vtysh = True
                    continue
                elif in_vtysh and cmd == "-c":
                    # Skip the "-c" flag, the next item is the command
                    continue
                elif in_vtysh and not cmd.startswith("-"):
                    # This is a vtysh command
                    vtysh_commands.append(cmd)
                elif in_vtysh and cmd.startswith("-"):
                    break
            
            if vtysh_commands:
                return execute_vtysh_command(device_id, vtysh_commands, timeout, device_name)
        
        # Fallback to system FRR
        check_frr_availability()
        result = subprocess.run(cmd_list, capture_output=True, text=True, timeout=timeout)
        if result.returncode != 0:
            logging.error(f"[BGP] vtysh command failed: {result.stderr}")
            # Check if the error is about local system as neighbor (common BGP error)
            if "Can not configure the local system as neighbor" in result.stderr:
                raise RuntimeError("Cannot configure local system as BGP neighbor")
            else:
                raise subprocess.CalledProcessError(result.returncode, cmd_list, result.stdout, result.stderr)
        return result
    except subprocess.TimeoutExpired:
        logging.error(f"[BGP] vtysh command timeout: {' '.join(cmd_list)}")
        raise RuntimeError("FRR command timeout - daemon may be unresponsive")
    except FileNotFoundError:
        logging.error("[BGP] vtysh command not found")
        raise RuntimeError("FRR not installed or not in PATH")

def start_bgp(device_id, iface, config, device_name=None):
    """[Legacy system-FRR path — no-op in docker-per-device deployment.]

    This helper predates the docker-FRR architecture; it issues vtysh
    against the *host's* system FRR. In the current deployment FRR
    runs inside the device's container instead, started via
    utils/frr_docker.start_frr_container + configure_bgp_neighbor.
    Kept for legacy installs without DOCKER_FRR_AVAILABLE; returns
    immediately when docker FRR is in use.
    """
    if DOCKER_FRR_AVAILABLE:
        logging.debug("[BGP] start_bgp() skipped — docker FRR in use")
        return None
    neighbor = config.get("neighbor_ip")
    asn = config.get("asn")
    remote_asn = config.get("remote_asn")
    update_source = config.get("update_source")
    protocol = config.get("protocol", "ipv4")  # Default to IPv4 for backward compatibility

    if not (asn and remote_asn and neighbor and update_source):
        logging.error(f"[BGP] Missing required BGP config fields")
        return

    # Ensure FRR container is running for this device
    if DOCKER_FRR_AVAILABLE:
        try:
            # Get device configuration from the interface parameter
            device_config = {
                "device_name": f"device_{device_id}",
                "ipv4": update_source if protocol == "ipv4" else "",
                "ipv6": update_source if protocol == "ipv6" else "",
                "vlan": "0"  # Default, will be updated based on actual device config
            }
            
            # Start FRR container for this device
            container_name = start_frr_container(device_id, device_config)
            logging.info(f"[BGP] FRR container started for device {device_id}: {container_name}")
        except Exception as e:
            logging.warning(f"[BGP] Failed to start FRR container for {device_id}: {e}")
            # Continue with system FRR as fallback

    is_restart = device_id in BGP_INSTANCES

    cmd = [
        "vtysh",
        "-c", "configure terminal",
        "-c", f"router bgp {asn}",
    ]

    if is_restart:
        logging.info(f"[BGP] Updating existing BGP session for {device_id}")
    else:
        logging.info(f"[BGP] Starting new BGP session for {device_id}")
    
    # Always configure neighbor (including update-source and timers) to ensure configuration is current
    cmd += [
        "-c", f"  neighbor {neighbor} remote-as {remote_asn}",
        "-c", f"  neighbor {neighbor} update-source {update_source}",
    ]
    
    # Add timer configuration if provided
    keepalive = config.get("keepalive", "30")
    hold_time = config.get("hold_time", "90")
    cmd += [
        "-c", f"  neighbor {neighbor} timers {keepalive} {hold_time}",
        "-c", f"  neighbor {neighbor} timers connect {CONNECT_RETRY}",
    ]

    # Configure address-family based on protocol
    if protocol.lower() == "ipv6":
        # IPv6 address-family configuration
        cmd += [
            "-c", f"  address-family ipv6 unicast",
            "-c", f"    neighbor {neighbor} activate",
            "-c", f"  exit",  # exit ipv6 address-family
            "-c", f"exit"     # exit config terminal
        ]
    else:
        # IPv4 address-family configuration (default)
        cmd += [
            "-c", f"  address-family ipv4 unicast",
            "-c", f"    neighbor {neighbor} activate",
            "-c", f"  exit",  # exit ipv4 address-family
            "-c", f"exit"     # exit config terminal
        ]

    try:
        safe_vtysh_command(cmd, device_id=device_id, device_name=device_name)
        logging.info(f"[BGP] BGP {'resumed' if is_restart else 'started'} for {device_id} ({protocol.upper()})")
    except (subprocess.CalledProcessError, RuntimeError) as e:
        logging.error(f"[BGP ERROR] Failed to {'resume' if is_restart else 'start'} BGP for {device_id} ({protocol.upper()}): {e}")
        raise e  # Re-raise the exception so the server can handle it properly

    BGP_INSTANCES[device_id] = {
        "iface": iface,
        "asn": asn,
        "neighbor": neighbor,
        "remote_asn": remote_asn,
        "mode": config.get("mode", "eBGP"),
        "protocol": protocol,
        "active": True
    }


def start_dual_stack_bgp(device_id, iface, config):
    """[Legacy system-FRR path — no-op in docker-per-device deployment.]
    See start_bgp() docstring for context.
    """
    if DOCKER_FRR_AVAILABLE:
        logging.debug("[BGP] start_dual_stack_bgp() skipped — docker FRR in use")
        return None
    neighbor_ipv4 = config.get("neighbor_ipv4")
    neighbor_ipv6 = config.get("neighbor_ipv6")
    asn = config.get("asn")
    remote_asn = config.get("remote_asn")
    update_source_ipv4 = config.get("update_source_ipv4")
    update_source_ipv6 = config.get("update_source_ipv6")

    if not (asn and remote_asn and neighbor_ipv4 and neighbor_ipv6 and update_source_ipv4 and update_source_ipv6):
        logging.error(f"[BGP] Missing required dual-stack BGP config fields")
        return

    # Ensure FRR container is running for this device
    if DOCKER_FRR_AVAILABLE:
        try:
            # Get device configuration from the interface parameter
            device_config = {
                "device_name": f"device_{device_id}",
                "ipv4": update_source_ipv4,
                "ipv6": update_source_ipv6,
                "vlan": "0"  # Default, will be updated based on actual device config
            }
            
            # Start FRR container for this device
            container_name = start_frr_container(device_id, device_config)
            logging.info(f"[BGP] FRR container started for device {device_id}: {container_name}")
        except Exception as e:
            logging.warning(f"[BGP] Failed to start FRR container for {device_id}: {e}")
            # Continue with system FRR as fallback

    is_restart = device_id in BGP_INSTANCES

    cmd = [
        "vtysh",
        "-c", "configure terminal",
        "-c", f"router bgp {asn}",
    ]

    if is_restart:
        logging.info(f"[BGP] Updating existing dual-stack BGP session for {device_id}")
    else:
        logging.info(f"[BGP] Starting new dual-stack BGP session for {device_id}")
    
    # Add timer configuration if provided
    keepalive = config.get("keepalive", "30")
    hold_time = config.get("hold_time", "90")
    
    # Configure IPv4 neighbor
    cmd += [
        "-c", f"  neighbor {neighbor_ipv4} remote-as {remote_asn}",
        "-c", f"  neighbor {neighbor_ipv4} update-source {update_source_ipv4}",
        "-c", f"  neighbor {neighbor_ipv4} timers {keepalive} {hold_time}",
        "-c", f"  neighbor {neighbor_ipv4} timers connect {CONNECT_RETRY}",
    ]
    
    # Configure IPv6 neighbor
    cmd += [
        "-c", f"  neighbor {neighbor_ipv6} remote-as {remote_asn}",
        "-c", f"  neighbor {neighbor_ipv6} update-source {update_source_ipv6}",
        "-c", f"  neighbor {neighbor_ipv6} timers {keepalive} {hold_time}",
        "-c", f"  neighbor {neighbor_ipv6} timers connect {CONNECT_RETRY}",
    ]

    # Configure IPv4 address-family
    cmd += [
        "-c", f"  address-family ipv4 unicast",
        "-c", f"    neighbor {neighbor_ipv4} activate",
        "-c", f"  exit",  # exit ipv4 address-family
    ]
    
    # Try to configure IPv6 address-family, but handle gracefully if not supported
    cmd_ipv6 = cmd + [
        "-c", f"  address-family ipv6 unicast",
        "-c", f"    neighbor {neighbor_ipv6} activate",
        "-c", f"  exit",  # exit ipv6 address-family
        "-c", f"exit"     # exit config terminal
    ]

    try:
        # First try the full dual-stack configuration
        safe_vtysh_command(cmd_ipv6, device_id=device_id)
        logging.info(f"[BGP] Dual-stack BGP {'resumed' if is_restart else 'started'} for {device_id}")
    except (subprocess.CalledProcessError, RuntimeError) as e:
        # If IPv6 fails, try IPv4-only configuration
        logging.warning(f"[BGP] IPv6 address-family not supported, falling back to IPv4-only for {device_id}")
        cmd_ipv4_only = cmd + ["-c", f"exit"]  # exit config terminal

        try:
            safe_vtysh_command(cmd_ipv4_only, device_id=device_id)
            logging.info(f"[BGP] IPv4-only BGP {'resumed' if is_restart else 'started'} for {device_id} (IPv6 not supported)")
        except (subprocess.CalledProcessError, RuntimeError) as e2:
            logging.error(f"[BGP ERROR] Failed to {'resume' if is_restart else 'start'} BGP for {device_id}: {e2}")
            raise e2

    BGP_INSTANCES[device_id] = {
        "iface": iface,
        "asn": asn,
        "neighbor_ipv4": neighbor_ipv4,
        "neighbor_ipv6": neighbor_ipv6,
        "remote_asn": remote_asn,
        "mode": config.get("mode", "eBGP"),
        "protocol": "dual-stack",
        "active": True
    }


"""def start_bgp(device_id, iface, config):
    cmd = build_bgp_cmd(device_id, iface, config)
    try:
        subprocess.run(cmd, check=True)
        logging.info(f"[BGP] Started BGP session for {device_id}")
    except subprocess.CalledProcessError as e:
        logging.error(f"[BGP] Failed to start BGP for {device_id}: {e}")
        return

    # Register in memory
    BGP_INSTANCES[device_id] = {
        "iface": iface,
        "asn": config.get("asn"),
        "neighbor": config.get("neighbor_ip"),
        "remote_asn": config.get("remote_asn"),
        "mode": config.get("mode", "eBGP"),
        "active": True
    }"""

def build_bgp_cmd(device_id, iface, config):
    asn = config.get("asn")
    neighbor = config.get("neighbor_ip")
    remote_asn = config.get("remote_asn")
    mode = config.get("mode", "eBGP")
    update_src = config.get("update_source")

    if not all([asn, neighbor, remote_asn]):
        raise ValueError("Missing BGP configuration values")

    cmd = [
        "vtysh",
        "-c", "configure terminal",
        "-c", f"router bgp {asn}",
        "-c", f"  neighbor {neighbor} remote-as {remote_asn}",
    ]

    if update_src:
        cmd.append(f"-c")
        cmd.append(f"  neighbor {neighbor} update-source {update_src}")

    cmd += [
        "-c", "  address-family ipv4 unicast",
        "-c", f"    neighbor {neighbor} activate",
        "-c", "  exit-address-family",
        "-c", "exit"
    ]
    return cmd



def build_bgp_stop_cmd(device_id):
    instance = BGP_INSTANCES.get(device_id)
    if not instance:
        logging.warning(f"[BGP] No active instance to stop for device {device_id}")
        return [
            "vtysh",
            "-c", "configure terminal",
            "-c", "no router bgp 65000",  # fallback ASN
            "-c", "end",
            "-c", "write memory"
        ]

    asn = instance["asn"]
    return [
        "vtysh",
        "-c", "configure terminal",
        "-c", f"no router bgp {asn}",
        "-c", "end",
        "-c", "write memory"
    ]


def stop_bgp(device_id):
    """Stop BGP on a device.

    v0.5.403 (audit bgp T3): pre-fix, this function ONLY flipped
    the `active` bool on the in-memory BGP_INSTANCES entry and
    returned. NO vtysh call, NO `no router bgp`, NO container
    action. The client's status showed "BGP stopped" while the
    FRR peer kept sending KEEPALIVE / UPDATE — the operator
    saw the peer session stay UP in `show bgp summary` on the
    other side even after clicking Stop. Same "DB lies about
    live state" class as v0.5.396 M3 / v0.5.398 O2 / v0.5.399 P2.
    Fix: issue the real vtysh `no router bgp <asn> [vrf <name>]`
    into the device's FRR container so the router-mode is torn
    down. Kept the BGP_INSTANCES bool flip for the legacy non-
    docker path but it's now paired with the real teardown.
    """
    if device_id not in BGP_INSTANCES:
        logging.warning(f"[BGP] No active BGP found for device {device_id}")
        return

    instance = BGP_INSTANCES[device_id]
    asn = instance.get("asn", 65000)

    # v0.5.403 T3: real teardown for docker deployment.
    if DOCKER_FRR_AVAILABLE:
        try:
            container, ctx_asn, _neigh, router_clause, err = (
                _resolve_bgp_context(device_id)
            )
        except Exception as _exc:
            logging.error(f"[BGP] stop_bgp: context lookup failed for {device_id}: {_exc}")
            container, router_clause, err = None, None, str(_exc)
        if err or container is None or router_clause is None:
            # Even if we can't resolve context (VRF gone, container
            # gone), flip the in-memory bool so subsequent stats
            # don't lie about it being active. Log the reason so
            # the operator can see why the real teardown was
            # skipped.
            logging.warning(
                f"[BGP] stop_bgp: could not issue real teardown for "
                f"{device_id} ({err or 'no container'}). Marking "
                f"in-memory instance inactive only."
            )
            instance["active"] = False
            return
        # Router clause is either "router bgp <asn>" or
        # "router bgp <asn> vrf <name>". The teardown is `no <router_clause>`.
        _teardown_lines = [
            "configure terminal",
            f"no {router_clause}",
            "end",
            "write memory",
        ]
        ok, out = _exec_vtysh_lines(container, _teardown_lines)
        if ok:
            logging.info(f"[BGP] stop_bgp: `no {router_clause}` succeeded for device {device_id}")
        else:
            logging.error(
                f"[BGP] stop_bgp: teardown vtysh returned error for "
                f"{device_id}: {out[:300]}"
            )
        # Regardless of teardown outcome, mark inactive so we don't
        # keep reporting the peer as up.
        instance["active"] = False
        return

    # Legacy non-docker path: no vtysh available, just flip the bool.
    logging.info(f"[BGP] Marking BGP instance {device_id} as inactive (legacy non-docker path)")
    instance["active"] = False





def cleanup_device_routes(device_id):
    """[Legacy system-FRR path — no-op in docker-per-device deployment.]
    BGP route cleanup in docker mode happens automatically when the
    container is removed via stop_frr_container(remove=True).
    """
    if DOCKER_FRR_AVAILABLE:
        logging.debug("[BGP] cleanup_device_routes() skipped — docker FRR in use")
        return
    if device_id not in BGP_ROUTES:
        return
    
    instance = BGP_INSTANCES.get(device_id)
    if not instance:
        logging.warning(f"[BGP] No BGP instance found for route cleanup: {device_id}")
        return
    
    asn = instance.get("asn")
    if not asn:
        logging.error(f"[BGP] Missing ASN for route cleanup: {device_id}")
        return
    
    routes_to_cleanup = BGP_ROUTES[device_id].copy()
    logging.info(f"[BGP] Cleaning up {len(routes_to_cleanup)} routes for device {device_id}")
    
    # Withdraw all advertised routes
    for route in routes_to_cleanup:
        try:
            withdraw_cmd = [
                "vtysh",
                "-c", "configure terminal",
                "-c", f"router bgp {asn}",
                "-c", f"  address-family ipv4 unicast",
                "-c", f"    no network {route}",
                "-c", "  exit-address-family",
                "-c", "exit"
            ]
            safe_vtysh_command(withdraw_cmd)
            logging.info(f"[BGP] Withdrew route {route} during cleanup")
        except (subprocess.CalledProcessError, RuntimeError) as e:
            logging.warning(f"[BGP] Failed to withdraw route {route} during cleanup: {e}")
    
    # Clean up route-maps for this device.
    # v0.5.403 (audit bgp T5): pre-fix, the cleanup issued
    # `no route-map RM_<devid>_*` — vtysh HAS NO GLOB SYNTAX. FRR
    # rejected the line as `% Unknown command` (silent DEBUG log
    # only; T2 fix now surfaces this too). Result: EVERY advertise
    # cycle for this device left a fresh RM_<devid>_<ts>_<ctr>_<uuid>
    # route-map orphaned in the container's running-config. Over
    # months of ops on srv06 this leaked hundreds of route-maps
    # per device. Fix: enumerate route-maps matching the device's
    # prefix via `show running-config | include ^route-map RM_<devid>_`
    # and issue an explicit `no route-map <exact_name>` per entry.
    _rm_prefix = f"RM_{device_id[:8]}_"
    try:
        _list_cmd = [
            "vtysh",
            "-c", f"show running-config | include ^route-map {_rm_prefix}",
        ]
        try:
            _list_result = subprocess.run(
                _list_cmd, capture_output=True, text=True, timeout=5,
            )
            _lines = (_list_result.stdout or "").splitlines()
        except Exception as _list_exc:
            logging.debug(
                f"[BGP] route-map enumerate failed for {device_id}: "
                f"{_list_exc}"
            )
            _lines = []
        # Parse names from lines like `route-map RM_abcd1234_1698... permit 10`
        _names = set()
        for _ln in _lines:
            _parts = _ln.split()
            # `route-map <name> permit <seq>`
            if len(_parts) >= 2 and _parts[0] == "route-map":
                _cand = _parts[1]
                if _cand.startswith(_rm_prefix):
                    _names.add(_cand)
        if _names:
            _cleanup_cmd = ["vtysh", "-c", "configure terminal"]
            for _n in sorted(_names):
                _cleanup_cmd.extend(["-c", f"no route-map {_n}"])
            _cleanup_cmd.extend(["-c", "exit"])
            safe_vtysh_command(_cleanup_cmd)
            logging.info(
                f"[BGP] Cleaned up {len(_names)} route-map(s) for "
                f"device {device_id}: {sorted(_names)}"
            )
        else:
            logging.debug(f"[BGP] No route-maps to clean up for device {device_id}")
    except (subprocess.CalledProcessError, RuntimeError) as e:
        logging.debug(f"[BGP] route-map cleanup failed for {device_id}: {e}")
    
    # Remove from tracking
    del BGP_ROUTES[device_id]

def remove_bgp_config(device_id):
    """[Legacy system-FRR path — no-op in docker-per-device deployment.]
    Container teardown removes the entire BGP instance in docker mode.
    """
    if DOCKER_FRR_AVAILABLE:
        logging.debug("[BGP] remove_bgp_config() skipped — docker FRR in use")
        return
    instance = BGP_INSTANCES.get(device_id)
    if not instance:
        logging.warning(f"[BGP] No instance found for removal: {device_id}")
        return

    asn = instance.get("asn")
    if not asn:
        logging.error(f"[BGP] Missing ASN for device {device_id}")
        return

    # First, clean up all routes
    cleanup_device_routes(device_id)

    # Build command to remove all neighbors for this device
    cmd = [
        "vtysh", "-c", "configure terminal",
        "-c", f"router bgp {asn}",
    ]

    # Handle different BGP instance types
    if instance.get("protocol") == "dual-stack":
        # Dual-stack configuration - remove both IPv4 and IPv6 neighbors
        neighbor_ipv4 = instance.get("neighbor_ipv4")
        neighbor_ipv6 = instance.get("neighbor_ipv6")
        
        if neighbor_ipv4:
            cmd.extend(["-c", f"no neighbor {neighbor_ipv4}"])
        if neighbor_ipv6:
            cmd.extend(["-c", f"no neighbor {neighbor_ipv6}"])
            
        logging.info(f"[BGP] Removing dual-stack neighbors {neighbor_ipv4}, {neighbor_ipv6} from ASN {asn} for device {device_id}")
    else:
        # Single neighbor configuration (IPv4 or IPv6)
        neighbor = instance.get("neighbor")
        if neighbor:
            cmd.extend(["-c", f"no neighbor {neighbor}"])
            logging.info(f"[BGP] Removing neighbor {neighbor} from ASN {asn} for device {device_id}")
        else:
            logging.error(f"[BGP] Missing neighbor for device {device_id}")
            return

    cmd.append("-c")
    cmd.append("exit")

    try:
        safe_vtysh_command(cmd, device_id=device_id)
        del BGP_INSTANCES[device_id]
        logging.info(f"[BGP] Successfully removed BGP configuration for device {device_id}")
    except (subprocess.CalledProcessError, RuntimeError) as e:
        logging.warning(f"[BGP REMOVE ERROR] {e}")
        # Still remove from tracking even if FRR command failed
        if device_id in BGP_INSTANCES:
            del BGP_INSTANCES[device_id]
    
    # Stop and remove FRR container for this device
    if DOCKER_FRR_AVAILABLE:
        try:
            stop_frr_container(device_id)
            logging.info(f"[BGP] FRR container stopped for device {device_id}")
        except Exception as e:
            logging.warning(f"[BGP] Failed to stop FRR container for {device_id}: {e}")

def cleanup_all_bgp_routes():
    """Clean up all BGP routes and configurations. Useful for system shutdown."""
    logging.info("[BGP] Starting cleanup of all BGP routes and configurations")
    
    # Get list of all device IDs to avoid modification during iteration
    device_ids = list(BGP_INSTANCES.keys())
    
    for device_id in device_ids:
        try:
            cleanup_device_routes(device_id)
            remove_bgp_config(device_id)
        except Exception as e:
            logging.error(f"[BGP] Error during cleanup of device {device_id}: {e}")
    
    # Clear all tracking dictionaries
    BGP_INSTANCES.clear()
    BGP_ROUTES.clear()
    
    # Clean up all Docker FRR containers
    if DOCKER_FRR_AVAILABLE:
        try:
            cleanup_all_containers()
            logging.info("[BGP] All Docker FRR containers cleaned up")
        except Exception as e:
            logging.warning(f"[BGP] Failed to cleanup Docker containers: {e}")
    
    logging.info("[BGP] Completed cleanup of all BGP routes and configurations")

def get_bgp_cleanup_status():
    """Get status of BGP cleanup - useful for monitoring."""
    return {
        "active_instances": len(BGP_INSTANCES),
        "total_routes": sum(len(routes) for routes in BGP_ROUTES.values()),
        "devices_with_routes": len(BGP_ROUTES),
        "instance_details": {
            device_id: {
                "asn": instance.get("asn"),
                "neighbor": instance.get("neighbor"),
                "active": instance.get("active", False),
                "route_count": len(BGP_ROUTES.get(device_id, []))
            }
            for device_id, instance in BGP_INSTANCES.items()
        }
    }


# ============================================================================
# BGP Route Generation Functions
# ============================================================================

def validate_prefix(prefix: str) -> bool:
    """Validate if a prefix is properly formatted and valid."""
    try:
        from ipaddress import ip_network
        network = ip_network(prefix, strict=False)
        
        # Check if it's a valid IPv4 or IPv6 network
        if network.version == 4:
            # IPv4 validation
            if network.prefixlen < 8 or network.prefixlen > 30:
                logging.warning(f"[BGP] IPv4 prefix length out of range (8-30): {prefix}")
                return False
                
            # Check if it's not a reserved/private network that shouldn't be advertised
            if network.is_private and network.prefixlen < 16:
                logging.warning(f"[BGP] Large private IPv4 network may not be suitable for advertisement: {prefix}")
                
        elif network.version == 6:
            # IPv6 validation
            if network.prefixlen < 16 or network.prefixlen > 64:
                logging.warning(f"[BGP] IPv6 prefix length out of range (16-64): {prefix}")
                return False
                
            # Check if it's not a reserved/private network that shouldn't be advertised
            if network.is_private and network.prefixlen < 32:
                logging.warning(f"[BGP] Large private IPv6 network may not be suitable for advertisement: {prefix}")
        else:
            logging.error(f"[BGP] Unsupported IP version: {network.version}")
            return False
            
        return True
    except Exception as e:
        logging.error(f"[BGP] Invalid prefix format: {prefix} - {e}")
        return False

def validate_route_config(route_config: Dict[str, Any]) -> Dict[str, Any]:
    """Validate route configuration parameters."""
    errors = []
    warnings = []
    
    # Validate prefixes
    prefixes = route_config.get("prefixes", [])
    if not prefixes:
        errors.append("No prefixes provided")
    else:
        valid_prefixes = []
        for prefix in prefixes:
            if validate_prefix(prefix):
                valid_prefixes.append(prefix)
            else:
                errors.append(f"Invalid prefix: {prefix}")
        route_config["prefixes"] = valid_prefixes
    
    # Validate AS path
    as_path = route_config.get("as_path", [])
    if as_path:
        for asn in as_path:
            if not isinstance(asn, int) or asn < 1 or asn > 4294967295:
                errors.append(f"Invalid ASN in AS path: {asn}")
    
    # Validate MED
    med = route_config.get("med", 0)
    if not isinstance(med, int) or med < 0 or med > 4294967295:
        errors.append(f"Invalid MED value: {med}")
    
    # Validate local preference
    local_pref = route_config.get("local_pref", 100)
    if not isinstance(local_pref, int) or local_pref < 0 or local_pref > 4294967295:
        errors.append(f"Invalid local preference: {local_pref}")
    
    # Validate origin
    origin = route_config.get("origin", "IGP")
    if origin.upper() not in ["IGP", "EGP", "INCOMPLETE"]:
        errors.append(f"Invalid origin: {origin}")
    
    # Validate communities
    communities = route_config.get("communities", [])
    if communities:
        for community in communities:
            if not isinstance(community, str) or ":" not in community:
                errors.append(f"Invalid community format: {community}")
            else:
                try:
                    parts = community.split(":")
                    if len(parts) != 2:
                        raise ValueError("Invalid format")
                    asn, value = int(parts[0]), int(parts[1])
                    if asn < 0 or asn > 65535 or value < 0 or value > 65535:
                        raise ValueError("Out of range")
                except ValueError:
                    errors.append(f"Invalid community: {community}")
    
    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "route_config": route_config
    }

def generate_random_prefixes(base_prefix: str, count: int, prefix_length: int = 24) -> List[str]:
    """Generate random IP prefixes for BGP advertisement."""
    try:
        from ipaddress import ip_network, IPv4Network
        
        # Validate base prefix first
        if not validate_prefix(f"{base_prefix.split('/')[0]}/{prefix_length}"):
            logging.error(f"[BGP] Invalid base prefix: {base_prefix}")
            return []
            
        base_net = ip_network(base_prefix)
        
        # Generate random prefixes within the base network
        prefixes = []
        for _ in range(count):
            # Generate random IP within the base network
            random_ip = str(base_net.network_address + random.randint(1, base_net.num_addresses - 2))
            prefix = f"{random_ip}/{prefix_length}"
            
            # Validate each generated prefix
            if validate_prefix(prefix):
                prefixes.append(prefix)
            else:
                logging.warning(f"[BGP] Generated invalid prefix, skipping: {prefix}")
        
        return prefixes
    except Exception as e:
        logging.error(f"[BGP] Error generating prefixes: {e}")
        return []


def _resolve_bgp_context(device_id: str):
    """Look up the FRR container + BGP ASN + neighbor + VRF clause for
    a device. Returns (container, asn, neighbor, router_clause, error)
    where router_clause is e.g. "router bgp 65000 vrf vrf-47dce96a348"
    or "router bgp 65000" for legacy non-VRF deployments. `error` is
    a string when something's missing, else None.

    Used by the three Route-Management dialog helpers below. Previously
    these helpers issued vtysh against the *host's* system FRR via
    safe_vtysh_command(), which doesn't exist in our docker-per-device
    deployment — every call from the GUI silently failed.
    """
    try:
        from utils.device_database import DeviceDatabase
        device = DeviceDatabase().get_device(device_id) if device_id else None
        if not device:
            return None, None, None, None, "Device not found"
        bgp_cfg = device.get("bgp_config") or {}
        if isinstance(bgp_cfg, str):
            try:
                bgp_cfg = json.loads(bgp_cfg)
            except Exception:
                bgp_cfg = {}
        asn = bgp_cfg.get("bgp_asn") or bgp_cfg.get("local_as") or 65000
        try:
            asn = int(asn)
        except (TypeError, ValueError):
            asn = 65000
        neighbor = (
            bgp_cfg.get("bgp_neighbor_ipv4")
            or bgp_cfg.get("bgp_neighbor_ipv6")
            or device.get("ipv4_gateway")
            or ""
        )
        if not DOCKER_FRR_AVAILABLE:
            return None, asn, neighbor, f"router bgp {asn}", "Docker FRR not available"

        from utils.frr_docker import FRRDockerManager
        frr_mgr = FRRDockerManager()
        container_name = frr_mgr._get_container_name(device_id, device.get("device_name"))
        try:
            container = frr_mgr.client.containers.get(container_name)
        except Exception:
            return None, asn, neighbor, None, f"FRR container {container_name} not running"

        # Build the VRF-aware `router bgp` clause.
        # v0.5.403 (audit bgp T1): fail-closed on VRF probe. Pre-fix,
        # if `ip -o link show <vrf>` returned non-zero (or timed out,
        # or the binary was missing, or the container wasn't ready
        # yet), the code silently downgraded `router_clause` to the
        # non-VRF form. All subsequent advertise / withdraw / route-
        # map attach lines then landed in the DEFAULT VRF — but the
        # interface with the update-source lives in the per-device
        # VRF, so the BGP peer stayed in Active/Connect forever with
        # no error surfaced to the operator. Same "silent wrong
        # default" class as v0.5.401 R4 (Intel-IOMMU-on-AMD). Fix:
        # when a VRF name is expected (i.e. device is in a per-
        # device VRF), require the probe to succeed. Return an error
        # if it doesn't so the caller can surface it.
        vrf_name = frr_mgr.vrf_name_for_device(device_id)
        router_clause = f"router bgp {asn}"
        if vrf_name:
            try:
                check = subprocess.run(
                    ["ip", "-o", "link", "show", vrf_name],
                    capture_output=True, text=True, timeout=2,
                )
                _probe_ok = check.returncode == 0 and (check.stdout or "").strip()
            except Exception as _probe_exc:
                logging.error(
                    f"[BGP] VRF probe for '{vrf_name}' (device "
                    f"{device_id}) raised: {_probe_exc}. Refusing "
                    f"to silently downgrade to non-VRF."
                )
                return (
                    None, asn, neighbor, None,
                    f"VRF probe raised for '{vrf_name}': {_probe_exc}",
                )
            if not _probe_ok:
                logging.error(
                    f"[BGP] VRF probe for '{vrf_name}' (device "
                    f"{device_id}) failed (rc={getattr(check, 'returncode', '?')}). "
                    f"Refusing to silently downgrade to non-VRF — "
                    f"peer would stay in Active/Connect forever."
                )
                return (
                    None, asn, neighbor, None,
                    f"VRF '{vrf_name}' probe failed — device VRF "
                    f"not visible from host. Ensure the FRR container "
                    f"is running and the per-device VRF is created.",
                )
            router_clause = f"router bgp {asn} vrf {vrf_name}"
        return container, asn, neighbor, router_clause, None
    except Exception as exc:
        return None, None, None, None, f"Context lookup failed: {exc}"


# v0.5.403 (audit bgp T2): vtysh error markers. Pre-fix, both this
# helper and execute_vtysh_command treated `exit_code == 0` as
# success. Problem: `vtysh` exits 0 even when INDIVIDUAL config
# lines are rejected with an error marker in the output. FRR's
# standard rejection prefixes are shown in the constant below;
# advertise_bgp_routes / withdraw_bgp_routes / configure_bgp_for_device
# all used to return success when FRR had actually rejected the
# neighbor / prefix / route-map. Operator saw "BGP configured"
# and the session never came up. Fix: scan output for any of
# these prefixes and treat their presence as failure.
_VTYSH_ERROR_MARKERS = (
    "% Unknown command",
    "% Malformed",
    "% Incomplete command",
    "% Ambiguous command",
    "% Same as remote-as",
    "% Command incomplete",
    "% BGP is already running",  # not an error per se, but call site cares
    "% Invalid",
    "% Cannot",
    "% Failed",
    "% Configuration Error",
)


def _vtysh_output_has_error(output: str) -> bool:
    """Return True if the vtysh output contains any FRR-style
    error marker (a line beginning with `%` that indicates command
    rejection). Excludes benign lines like `% Warning: ...` which
    FRR uses for non-fatal advisories."""
    if not output:
        return False
    for _line in output.splitlines():
        _stripped = _line.strip()
        if not _stripped.startswith("%"):
            continue
        # Warnings are advisory, not command-rejections.
        if _stripped.lower().startswith("% warning"):
            continue
        # An Apply sends the route targets of the tunnels again.
        if _stripped.lower().startswith("% rt specified already configured"):
            continue
        for _mark in _VTYSH_ERROR_MARKERS:
            if _mark.lower() in _stripped.lower():
                return True
        # Fallback: any other `%`-prefixed line that isn't a
        # warning is treated as a rejection. FRR is conservative
        # about emitting `%` prefixes — legitimate output uses
        # different formatting.
        return True
    return False


def _exec_vtysh_lines(container, lines):
    """Run a list of vtysh -c commands inside the device's FRR
    container. Returns (success, output).

    v0.5.403 (audit bgp T2): exit code alone is insufficient —
    vtysh exits 0 even on `% Unknown command` / `% Malformed` /
    `% Same as remote-as` (which FRR emits when the operator's
    ASN matches the neighbor's, a very common misconfig on lab
    scale-out topologies). Now: also scan output for FRR error
    markers. Returns (False, output) if any marker found so the
    caller can log the rejection instead of blindly reporting
    success to the client.
    """
    cmd = ["vtysh"]
    for line in lines:
        cmd.extend(["-c", line])
    try:
        result = container.exec_run(cmd)
        output = result.output.decode("utf-8", errors="ignore") if isinstance(result.output, bytes) else str(result.output or "")
        if result.exit_code != 0:
            return False, output
        if _vtysh_output_has_error(output):
            logging.warning(
                f"[BGP] vtysh exit 0 but output contained FRR "
                f"error marker: {output[:300]}"
            )
            return False, output
        return True, output
    except Exception as exc:
        return False, str(exc)


def advertise_bgp_routes(device_id: str, route_config: Dict[str, Any]) -> Dict[str, Any]:
    """Advertise BGP routes for a device via its FRR container.

    Args:
        device_id: Device identifier
        route_config: Route configuration containing:
            - prefixes: List of prefixes to advertise
            - as_path: AS path for the routes
            - med: Multi-Exit Discriminator
            - local_pref: Local preference
            - origin: Route origin (IGP, EGP, INCOMPLETE)
            - communities: BGP communities

    Issues all vtysh commands inside `ostg-frr-<device_id>`, scoped
    to the device's per-device VRF instance — previously this used
    `safe_vtysh_command` against host system FRR which doesn't exist
    in our deployment model.
    """
    # Validate route configuration first.
    validation_result = validate_route_config(route_config.copy())
    if not validation_result["valid"]:
        logging.error(f"[BGP] Route validation failed for device {device_id}: {validation_result['errors']}")
        return {"error": f"Route validation failed: {', '.join(validation_result['errors'])}"}
    route_config = validation_result["route_config"]
    if validation_result["warnings"]:
        logging.warning(f"[BGP] Route warnings for device {device_id}: {validation_result['warnings']}")

    # Resolve the FRR container + VRF-scoped router clause.
    container, asn, neighbor, router_clause, error = _resolve_bgp_context(device_id)
    if error or not container:
        logging.error(f"[BGP] {error or 'Container unavailable'} for device {device_id}")
        return {"error": error or "BGP context unavailable"}

    prefixes = route_config.get("prefixes", [])
    if not prefixes:
        return {"error": "No valid prefixes provided"}

    as_path = route_config.get("as_path", [])
    med = route_config.get("med", 0)
    local_pref = route_config.get("local_pref", 100)
    origin = route_config.get("origin", "IGP")
    communities = route_config.get("communities", [])

    # 1) Route-map for custom attributes.
    # v0.5.403 (audit bgp T4): route-map name uniqueness. Pre-fix,
    # the name was f"RM_{device_id[:8]}_{int(time.time())}" — two
    # advertise calls within the same second on the same device
    # produced IDENTICAL names. The second `route-map RM_... permit 10`
    # entered configure-mode against the existing name and
    # OVERWROTE its `set as-path/metric/local-preference/community`
    # attributes. Any routes still attached to that route-map on
    # the neighbor got the new attributes applied silently. Fix:
    # append a monotonic counter + a random suffix so back-to-back
    # advertises always get distinct names.
    _rm_counter = _next_route_map_counter()
    import uuid as _uuid
    route_map_name = (
        f"RM_{device_id[:8]}_{int(time.time())}"
        f"_{_rm_counter}_{_uuid.uuid4().hex[:6]}"
    )
    route_map_lines = ["configure terminal", f"route-map {route_map_name} permit 10"]
    if as_path:
        route_map_lines.append(f" set as-path prepend {' '.join(map(str, as_path))}")
    if med and med > 0:
        route_map_lines.append(f" set metric {med}")
    if local_pref and local_pref != 100:
        route_map_lines.append(f" set local-preference {local_pref}")
    if origin and origin.upper() != "IGP":
        route_map_lines.append(f" set origin {origin.lower()}")
    if communities:
        route_map_lines.append(f" set community {' '.join(communities)}")
    route_map_lines.extend(["exit"])

    ok, output = _exec_vtysh_lines(container, route_map_lines)
    if not ok:
        logging.warning(f"[BGP] Route-map setup partial for {device_id}: {output[:300]}")

    # 2) Attach route-map to the neighbor in both AFs (best-effort —
    #    only the AF the neighbor speaks will actually take it).
    if neighbor:
        rm_attach_lines = [
            "configure terminal",
            router_clause,
            " address-family ipv4 unicast",
            f"  neighbor {neighbor} route-map {route_map_name} out",
            " exit-address-family",
            " address-family ipv6 unicast",
            f"  neighbor {neighbor} route-map {route_map_name} out",
            " exit-address-family",
            "exit",
        ]
        _exec_vtysh_lines(container, rm_attach_lines)

    # 3) Advertise each prefix in its address family.
    advertised_routes = []
    from ipaddress import ip_network
    for prefix in prefixes:
        try:
            network = ip_network(prefix, strict=False)
            af = "ipv4 unicast" if network.version == 4 else "ipv6 unicast"
            net_lines = [
                "configure terminal",
                router_clause,
                f" address-family {af}",
                f"  network {prefix}",
                " exit-address-family",
                "exit",
            ]
            ok, _ = _exec_vtysh_lines(container, net_lines)
            if ok:
                advertised_routes.append(prefix)
                logging.info(f"[BGP] Advertised {af} route {prefix} for device {device_id}")
            else:
                logging.error(f"[BGP] Failed to advertise route {prefix} for {device_id}")
        except Exception as exc:
            logging.error(f"[BGP] Error advertising {prefix}: {exc}")

    if device_id not in BGP_ROUTES:
        BGP_ROUTES[device_id] = []
    BGP_ROUTES[device_id].extend(advertised_routes)

    return {
        "device_id": device_id,
        "advertised_routes": advertised_routes,
        "route_map": route_map_name,
        "total_routes": len(advertised_routes),
    }


def withdraw_bgp_routes(device_id: str, prefixes: List[str] = None) -> Dict[str, Any]:
    """Withdraw BGP routes for a device via its FRR container.

    Args:
        device_id: Device identifier
        prefixes: Specific prefixes to withdraw (if None, withdraw all
                  previously advertised via this module's tracker)

    Issues `no network <prefix>` inside the device's FRR container
    under the VRF-scoped `router bgp` block.
    """
    container, _asn, _neighbor, router_clause, error = _resolve_bgp_context(device_id)
    if error or not container:
        logging.error(f"[BGP] {error or 'Container unavailable'} for device {device_id}")
        return {"error": error or "BGP context unavailable"}

    if prefixes is None:
        prefixes = BGP_ROUTES.get(device_id, [])
    if not prefixes:
        return {"message": "No routes to withdraw"}

    withdrawn_routes = []
    from ipaddress import ip_network
    for prefix in prefixes:
        try:
            network = ip_network(prefix, strict=False)
            af = "ipv4 unicast" if network.version == 4 else "ipv6 unicast"
            lines = [
                "configure terminal",
                router_clause,
                f" address-family {af}",
                f"  no network {prefix}",
                " exit-address-family",
                "exit",
            ]
            ok, _ = _exec_vtysh_lines(container, lines)
            if ok:
                withdrawn_routes.append(prefix)
                logging.info(f"[BGP] Withdrew {af} route {prefix} for device {device_id}")
            else:
                logging.error(f"[BGP] Failed to withdraw route {prefix} for {device_id}")
        except Exception as exc:
            logging.error(f"[BGP] Error withdrawing {prefix}: {exc}")

    if device_id in BGP_ROUTES:
        BGP_ROUTES[device_id] = [r for r in BGP_ROUTES[device_id] if r not in withdrawn_routes]

    return {
        "device_id": device_id,
        "withdrawn_routes": withdrawn_routes,
        "total_withdrawn": len(withdrawn_routes),
    }


def get_bgp_routes(device_id: str = None) -> Dict[str, Any]:
    """
    Get BGP routes for a device or all devices.
    
    Args:
        device_id: Specific device ID (if None, return all)
    """
    if device_id:
        if device_id not in BGP_ROUTES:
            return {"device_id": device_id, "routes": []}
        
        return {
            "device_id": device_id,
            "routes": BGP_ROUTES[device_id],
            "total_routes": len(BGP_ROUTES[device_id])
        }
    else:
        return {
            "all_routes": BGP_ROUTES,
            "total_devices": len(BGP_ROUTES)
        }


def generate_bgp_test_routes(device_id: str, route_count: int = 10, 
                           base_prefix: str = "10.0.0.0/8") -> Dict[str, Any]:
    """
    Generate and advertise test BGP routes for a device.
    
    Args:
        device_id: Device identifier
        route_count: Number of routes to generate
        base_prefix: Base prefix for route generation
    """
    # Generate random prefixes
    prefixes = generate_random_prefixes(base_prefix, route_count)
    
    if not prefixes:
        return {"error": "Failed to generate prefixes"}
    
    # Configure test route attributes
    route_config = {
        "prefixes": prefixes,
        "as_path": [65000, 65001],  # Example AS path
        "med": random.randint(0, 100),
        "local_pref": 100,
        "origin": "IGP",
        "communities": ["65000:100", "65000:200"]
    }
    
    return advertise_bgp_routes(device_id, route_config)


# ─── v0.5.428: the BGP a device's FRR really runs ─────────────────────
#
# Stop, Start and Delete used to act on what the client sent and on the
# status flags in the database: a neighbor that was configured but not
# Established was never shut down, a Local AS edited but not applied
# produced a `router bgp` line FRR refuses, and vtysh's exit code (always
# 0) was taken as success. The helpers below read `show running-config`,
# change what is there with the AS number FRR runs, fail on any rejected
# line and read the config again before they report success.


class BgpFrrError(RuntimeError):
    """FRR did not take a BGP change. str() is a short reason that can go
    into a JSON error."""


_BGP_HEADER_RE = re.compile(r"router bgp (\d+(?:\.\d+)?)(?: vrf (\S+))?")
_BGP_FAMILIES = ("ipv4", "ipv6")


def normalize_neighbor_ip(value: Any) -> str:
    """A neighbor as FRR prints it (IPv6 lower-case and compressed)."""
    text = str(value or "").strip()
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return text


def split_bgp_neighbors(value: Any) -> List[str]:
    """Neighbors of a `bgp_neighbor_ipvX` field ("a, b", or a list), in
    order, without duplicates."""
    parts = value if isinstance(value, (list, tuple, set)) else re.split(r"[,;]", str(value or ""))
    return list(dict.fromkeys(ip for ip in (normalize_neighbor_ip(p) for p in parts) if ip))


def bgp_update_source(bgp_config: Dict[str, Any], family: str, device_id: str, own: Any, loopback: Any) -> str:
    """The source address that the BGP settings of a device name. After a
    change of its address they still have the former one, which Device Apply
    has removed: FRR could not connect from it. Then it is the device's own."""
    from utils.former_place import address_of, is_there_for
    source = str(bgp_config.get(f"bgp_update_source_{family}") or "").strip()
    own = str(own or "").split("/")[0].strip()
    if not source or not own or address_of(source) in (address_of(own), address_of(loopback)):
        return source
    if is_there_for(device_id, source):
        return source
    logging.warning(f"[BGP] {source} is not an address of {device_id} any more, its sessions start at {own}")
    return own


def bgp_config_neighbors(bgp_config: Any) -> List[str]:
    """Neighbors of a BGP config, without those of a family that is
    switched off (`ipvX_enabled` false)."""
    config = _config_dict(bgp_config)
    return [ip for af in _BGP_FAMILIES if config.get(f"{af}_enabled") is not False
            for ip in split_bgp_neighbors(config.get(f"bgp_neighbor_{af}"))]


def bgp_config_neighbor_names(bgp_config: Any) -> List[str]:
    """Every neighbor a BGP config mentions, spelled as the client wrote
    it: route-pool objects in FRR and in the database are named after
    that spelling."""
    config = _config_dict(bgp_config)
    names = [n.strip() for af in _BGP_FAMILIES
             for n in re.split(r"[,;]", str(config.get(f"bgp_neighbor_{af}") or ""))]
    pools = config.get("route_pools")
    return list(dict.fromkeys(n for n in [*names, *(pools if isinstance(pools, dict) else ())] if n))


def _neighbor_family(neighbor: str) -> str:
    return "ipv6" if ":" in neighbor else "ipv4"


def bgp_config_is_empty(bgp_config: Any) -> bool:
    """True when there is nothing in it but internal markers and empty
    values, e.g. the {"_marked_for_removal": true} a client leaves behind
    after a Delete. That is no config and must never be stored."""
    return all(str(k).startswith("_") or v in (None, "", [], {})
               for k, v in _config_dict(bgp_config).items())


def bgp_removed_families(bgp_config: Any) -> List[str]:
    """Address families the client deleted: `_removed_address_families`,
    in any letter case."""
    raw = _config_dict(bgp_config).get("_removed_address_families") or []
    wanted = {str(f).strip().lower() for f in ([raw] if isinstance(raw, str) else raw)}
    return [f for f in _BGP_FAMILIES if f in wanted]


def bgp_config_without_families(bgp_config: Any, families: List[str]) -> Dict[str, Any]:
    """Copy of a BGP config with these address families off (flag,
    neighbors, update-source, route pools) and the marker for them gone."""
    config = dict(_config_dict(bgp_config))
    config.pop("_removed_address_families", None)
    for family in families:
        config[f"{family}_enabled"] = False
        config[f"bgp_neighbor_{family}"] = ""
        config[f"bgp_update_source_{family}"] = ""
    if isinstance(config.get("route_pools"), dict):
        config["route_pools"] = {n: p for n, p in config["route_pools"].items()
                                 if _neighbor_family(n) not in families}
    return config


def _exec_output(result) -> str:
    output = getattr(result, "output", "")
    return output.decode("utf-8", errors="replace") if isinstance(output, bytes) else str(output or "")


def _exec_in_frr(container, command, timeout_sec: float):
    """Run a command in the container; BgpFrrError if that fails, e.g.
    because the container is stopped. Returns (exit code, output)."""
    from utils.frr_docker import _exec_run_with_timeout
    try:
        result = _exec_run_with_timeout(container, command, timeout_sec=timeout_sec)
    except Exception as exc:
        logging.error(f"[BGP] no access to FRR: {exc}")
        raise BgpFrrError(docker_reason(exc)) from exc
    if result is None:
        raise BgpFrrError("FRR did not answer")
    return result.exit_code, _exec_output(result)


def _vtysh_first_error(output: str) -> str:
    """First line with which FRR rejected a command, "" if none. Two of
    them have no `%`: the AS mismatch, after which every line runs in the
    wrong node, and a bgpd that died on the way."""
    for line in (output or "").splitlines():
        if (_vtysh_output_has_error(line) or line.strip().startswith("BGP is already running")
                or re.search(r"error reading from bgpd|connecting to bgpd\.*failed", line)):
            return " ".join(line.split())[:160]
    return ""


def read_bgp_running_config(container) -> str:
    """`show running-config` of the container; BgpFrrError if unreadable."""
    exit_code, output = _exec_in_frr(container, ["vtysh", "-c", "show running-config"], 8.0)
    if exit_code != 0 or not re.search(
        r"(?m)^(Current configuration:|frr version |interface |router )", output,
    ):
        raise BgpFrrError(_vtysh_first_error(output) or "could not read the FRR running config")
    return output


_CONFIG_NODE_RE = re.compile(r"(no )?(ip|ipv6) (route|prefix-list) |no (route-map|router bgp) ")


def vtysh_scripts(commands: List[str]) -> List[str]:
    """`commands` ("configure terminal" first) as scripts for `bash -c`.
    Linux takes at most 128 KiB in one argument, about 2,400 routes of a
    pool, so a long list is split, between commands of the config node.
    200 lines also stay below the exec timeout on a slow host (35 ms per
    line seen)."""
    parts: List[List[str]] = [[]]
    for line in commands:
        if len(parts[-1]) >= 200 and _CONFIG_NODE_RE.match(line):
            parts.append(["configure terminal"])
        parts[-1].append(line)
    return ["vtysh << 'EOF'\n" + "\n".join(part) + "\nEOF" for part in parts]


def apply_bgp_lines(container, lines: List[str]) -> None:
    """Send config-node lines to vtysh; BgpFrrError if FRR rejects one."""
    for script in vtysh_scripts(["configure terminal", *lines, "end", "write"]):
        logging.info(f"[BGP] Sending to FRR: {script}")
        exit_code, output = _exec_in_frr(container, ["bash", "-c", script], 15.0)
        error = _vtysh_first_error(output)
        if exit_code != 0 or error:
            logging.error(f"[BGP] FRR rejected the change (rc={exit_code}): {output[:1500]}")
            raise BgpFrrError(error or f"vtysh exit code {exit_code}")
    keep_the_peers(container)


def _bgp_blocks(running_config: str) -> List[tuple]:
    """Top-level blocks of a running config as (header, [lines])."""
    blocks: List[tuple] = []
    for raw in (running_config or "").splitlines():
        if not raw.strip() or raw.strip() == "!":
            continue
        if raw[:1].isspace():
            if blocks:
                blocks[-1][1].append(raw)
        elif raw.strip() not in ("exit", "exit-vrf", "end"):
            blocks.append((" ".join(raw.split()), []))
    return blocks


def _leave_evpn_to_the_vrf(container) -> None:
    """Delete the BGP instance without a VRF, if it has no neighbors: each
    container starts with one from its template. FRR takes advertise-all-vni
    in one instance only, and while this one is there, in no other. To call
    when bgpd runs: before that there is nothing to see."""
    ran = container.exec_run(["vtysh", "-c", "show running-config"])
    text = ran.output.decode("utf-8", "ignore") if isinstance(ran.output, bytes) else str(ran.output or "")
    for header, lines in _bgp_blocks(text):
        match = _BGP_HEADER_RE.fullmatch(header)
        if match and not match.group(2) and not any(line.split()[0] == "neighbor" for line in lines):
            _exec_vtysh_lines(container, ["configure terminal", f"no {header}", "end"])


def _device_bgp_blocks(running_config: str, vrf_name: str) -> List[Dict[str, Any]]:
    """The device's BGP instances, its VRF's one first. The default VRF
    also has one: the image's template creates it, without neighbors."""
    found = []
    for header, lines in _bgp_blocks(running_config):
        match = _BGP_HEADER_RE.fullmatch(header)
        if not match or (match.group(2) or "") not in ("", vrf_name or ""):
            continue
        neighbors: Dict[str, bool] = {}   # {neighbor: shut down?}
        unicast: Dict[str, List[str]] = {af: [] for af in _BGP_FAMILIES}   # address-family lines
        family = None
        for raw in lines:
            words = raw.split()
            if words[0] == "address-family":
                family = words[1] if words[2:] == ["unicast"] else None
            elif words[0] == "exit-address-family":
                family = None
            elif family in unicast:
                unicast[family].append(" ".join(words))
            if words[0] != "neighbor" or len(words) < 3:
                continue
            if words[2] == "remote-as":
                neighbors.setdefault(words[1], False)
            elif words[2] == "shutdown":
                neighbors[words[1]] = True
        found.append({"clause": header, "asn": match.group(1), "vrf": match.group(2) or "",
                      "neighbors": neighbors, "unicast": unicast})
    return sorted(found, key=lambda inst: not inst["vrf"])


def _require_bgpd(container) -> None:
    """With bgpd down the running config simply has no BGP in it."""
    if "bgpd is not running" in _exec_in_frr(container, "vtysh -c 'show bgp summary'", 8.0)[1]:
        raise BgpFrrError("bgpd is not running in the device's container")


def bgp_instance_in_frr(container, vrf_name: str) -> Optional[Dict[str, Any]]:
    """The BGP instance the device peers with: {clause, asn, vrf,
    neighbors: {ip: shut down?}}. It is the one in the device's VRF; the
    default VRF's only counts when it has neighbors or the device has no
    VRF. None when FRR runs no BGP for the device."""
    instances = _device_bgp_blocks(read_bgp_running_config(container), vrf_name)
    for inst in instances:
        if inst["vrf"] or inst["neighbors"] or not vrf_name:
            return inst
    if not instances:
        _require_bgpd(container)
    return None


def _null_routes(blocks: List[tuple]) -> Dict[tuple, str]:
    """{(ip|ipv6, prefix, vrf): `no ...` line} of the discard routes that
    route pools add."""
    routes = {}
    for header, lines in blocks:
        in_vrf = re.fullmatch(r"vrf (\S+)", header)
        for line in ([header] if not in_vrf else [" ".join(raw.split()) for raw in lines]):
            match = re.fullmatch(r"(ip|ipv6) route (\S+) Null0(?: vrf (\S+))?", line, re.I)
            if match:
                vrf = (in_vrf.group(1) if in_vrf else match.group(3)) or ""
                routes[(match.group(1), match.group(2), vrf)] = (
                    f"no {match.group(1)} route {match.group(2)} Null0" + (f" vrf {vrf}" if vrf else ""))
    return routes


def _prefix_lists(blocks: List[tuple]) -> Dict[tuple, set]:
    """{(ip|ipv6, name): the exact prefixes it permits}."""
    lists: Dict[tuple, set] = {}
    for header, _lines in blocks:
        match = re.fullmatch(r"(ip|ipv6) prefix-list (\S+) seq \d+ (permit|deny) (.+)", header)
        if match:
            prefixes = lists.setdefault((match.group(1), match.group(2)), set())
            if match.group(3) == "permit":
                prefixes.add(match.group(4))
    return lists


def _pool_neighbor(name: str) -> str:
    """The neighbor a route-pool object is named after ("10.77.0.2" for
    PL-EXPORT-10_77_0_2), "" for any other name."""
    match = re.fullmatch(r"(?:RM|PL)-(?:EXPORT|IMPORT)(?:-IPV6)?-(\w+)", name)
    for separator in ".:" if match else "":
        try:
            return str(ipaddress.ip_address(match.group(1).replace("_", separator)))
        except ValueError:
            pass
    return ""


def bgp_static_routes_of_others(running_config: str, vrf_name: str, own_list: str) -> set:
    """Prefixes that a prefix-list other than `own_list` permits: another
    BGP neighbor, OSPF or IS-IS redistributes their static route. The
    list of a neighbor that is no longer in FRR does not count."""
    neighbors = {n for inst in _device_bgp_blocks(running_config, vrf_name) for n in inst["neighbors"]}
    return {prefix for (_af, name), prefixes in _prefix_lists(_bgp_blocks(running_config)).items()
            if name != own_list and (not neighbors or _pool_neighbor(name) in {"", *neighbors})
            for prefix in prefixes}


# FRR has one `redistribute static` per address family. It names this
# route-map, which has one entry per neighbor with route pools; what a
# neighbor gets of them is up to its own RM-EXPORT-<slug> `out`. With the
# neighbor's own map there, only the pools applied last were in BGP.
_REDISTRIBUTE_MAPS = {"ipv4": "RM-EXPORT-ALL", "ipv6": "RM-EXPORT-IPV6-ALL"}


def _redistribute_lines(blocks: List[tuple], instances: List[Dict[str, Any]], family: str,
                        add: str = "", drop: Any = ()) -> tuple:
    """What makes BGP redistribute the pools of the neighbors FRR has, and
    of the prefix-list `add`, but not of the lists in `drop`: (lines for
    the route-map, {`router bgp` clause: lines for the address family})."""
    shared, af = _REDISTRIBUTE_MAPS[family], {"ipv4": "ip", "ipv6": "ipv6"}[family]
    neighbors = {n for inst in instances for n in inst["neighbors"]}
    wanted = [name for kind, name in _prefix_lists(blocks)
              if kind == af and name.startswith("PL-EXPORT-") and _pool_neighbor(name) in neighbors
              and name not in drop]
    wanted += [add] if add and add not in wanted else []

    entries = {}   # {sequence number: prefix-list}
    for header, lines in blocks:
        match = re.fullmatch(rf"route-map {shared} permit (\d+)", header)
        if match:
            entries[int(match.group(1))] = lines[0].split()[-1] if lines else ""
    free = (seq for seq in itertools.count(10, 10) if seq not in entries)
    map_lines = []
    for name in wanted:
        if name not in entries.values():
            map_lines += [f"route-map {shared} permit {next(free)}",
                          f"match {af} address prefix-list {name}", "exit"]
    map_lines += [f"no route-map {shared} permit {seq}" for seq, name in entries.items() if name not in wanted]

    line = f"redistribute static route-map {shared}"
    family_lines = {}
    for inst in instances:
        ours = next((l for l in inst["unicast"][family] if l.startswith("redistribute static route-map RM-EXPORT")), "")
        if ours and not wanted:
            family_lines[inst["clause"]] = [f"no {ours}"]
        elif ours and ours != line:
            family_lines[inst["clause"]] = [line]
    return map_lines, family_lines


def bgp_redistribute_lines(running_config: str, vrf_name: str, router_clause: str, family: str,
                           add: str = "", drop: str = "") -> tuple:
    """For a route-pool job of one neighbor: (route-map lines, address
    family lines) that add its prefix-list to what BGP redistributes, or
    take it out, without touching the pools of the other neighbors."""
    map_lines, family_lines = _redistribute_lines(
        _bgp_blocks(running_config), _device_bgp_blocks(running_config, vrf_name), family, add, [drop])
    if add:
        return map_lines, [f"redistribute static route-map {_REDISTRIBUTE_MAPS[family]}"]
    return map_lines, family_lines.get(router_clause, [])


def bgp_route_map_lines(running_config: str, name: str, body: List[str]) -> List[str]:
    """Lines that make route-map `name` one `permit 10` entry with `body`,
    whatever it was before.

    Not `no route-map` and then a new one: FRR 8.5.2's bgpd keeps a deleted
    map for 5 s, takes it for the new one of that name and crashes (signal
    11) when it advertises routes just then, as after a Start. It comes back
    without its neighbors."""
    lines, entry = [], f"route-map {name} permit 10"
    stale = []
    for header, old in _bgp_blocks(running_config):
        if header == entry:
            stale = [" ".join(line.split()) for line in old]
        elif header.startswith(f"route-map {name} "):
            lines.append(f"no {header}")
    return [*lines, entry, *(f"no {line}" for line in stale if line not in body), *body, "exit"]


def _drop_policy_lines(blocks: List[tuple], is_ours) -> List[str]:
    """`no` lines for the route-maps and prefix-lists `is_ours(name)`
    accepts, and for the pool routes only they redistribute. `blocks` is
    the config without the BGP being removed; an object something in
    there still uses stays."""
    lines = []
    maps = [n for n in dict.fromkeys(h.split()[1] for h, _l in blocks if h.startswith("route-map ")) if is_ours(n)]
    users = [raw.split() for h, ls in blocks if not re.match(r"(no )?route-map ", h) for raw in [h, *ls]]
    maps = [n for n in maps if not any(n in words for words in users)]
    lines += [f"no route-map {n}" for n in maps]

    lists = _prefix_lists(blocks)
    users = [raw.split() for h, ls in blocks for raw in [h, *ls]
             if not (h.startswith("route-map ") and h.split()[1] in maps)
             and not re.match(r"(ip|ipv6) prefix-list ", h)]
    gone = [key for key in lists if is_ours(key[1]) and not any(key[1] in words for words in users)]
    lines += [f"no {af} prefix-list {name}" for af, name in gone]

    kept = {(key[0], p) for key, prefixes in lists.items() if key not in gone for p in prefixes}
    freed = {(key[0], p) for key in gone for p in lists[key]} - kept
    lines += [line for (af, prefix, _vrf), line in _null_routes(blocks).items() if (af, prefix) in freed]
    return lines


def _bgp_removal_lines(running_config: str, device_id: str, vrf_name: str) -> List[str]:
    """All it takes to remove the device's BGP; empty when it is gone.

    The neighbors are shut down first. FRR closes their sessions without a
    word on `no router bgp`; with graceful restart, which our template turns
    on, the peer takes that for a restart and keeps our routes, for up to
    six minutes with FRR on the other side. A shutdown ends them at once.

    `router bgp` goes last. FRR 8.5.2's bgpd crashes (signal 11) when a
    route-map that was deleted and created again, as every re-apply of
    route pools does, is deleted right after the BGP that used it."""
    from utils.frr_docker import BGP_INBOUND_PERMIT_ALL_RM
    instances = _device_bgp_blocks(running_config, vrf_name)
    clauses = [inst["clause"] for inst in instances]

    def _is_ours(name):
        return bool(name in (BGP_INBOUND_PERMIT_ALL_RM, "PERMIT_ALL_EVPN")
                    or name.startswith(f"RM_{device_id[:8]}_")   # advertise_bgp_routes
                    or re.fullmatch(r"(RM|PL)-(EXPORT|IMPORT)(-.+)?", name))

    rest = [b for b in _bgp_blocks(running_config) if b[0] not in clauses]
    goodbye = []
    for inst in instances:
        up = [neighbor for neighbor, shut_down in inst["neighbors"].items() if not shut_down]
        if up:
            goodbye += [inst["clause"], *(f"neighbor {neighbor} shutdown" for neighbor in up), "exit"]
    return goodbye + _drop_policy_lines(rest, _is_ours) + [f"no {clause}" for clause in clauses]


def remove_bgp_from_frr(container, device_id: str, vrf_name: str) -> List[str]:
    """Remove the device's BGP from FRR: the `router bgp` of its VRF (and
    of the default VRF), the route-maps, prefix-lists and pool routes
    that belong to it. What OSPF or IS-IS uses stays. Doing it again is
    fine. Returns the neighbors it had; BgpFrrError when it is not gone
    afterwards."""
    running = read_bgp_running_config(container)
    instances = _device_bgp_blocks(running, vrf_name)
    if not instances:
        _require_bgpd(container)
    lines = _bgp_removal_lines(running, device_id, vrf_name)
    if lines:
        apply_bgp_lines(container, lines)
        left = _bgp_removal_lines(read_bgp_running_config(container), device_id, vrf_name)
        if left:
            raise BgpFrrError(f"FRR still has it after `{next(line for line in left if line.startswith('no '))}`")
    BGP_ROUTES.pop(device_id, None)
    BGP_INSTANCES.pop(device_id, None)
    return [n for inst in instances for n in inst["neighbors"]]


def _neighbor_removal_lines(running_config: str, vrf_name: str, is_gone, spellings: List[str],
                            families: Any = ()) -> List[str]:
    """The lines _remove_neighbors sends; policies first, see
    _bgp_removal_lines."""
    blocks, instances = _bgp_blocks(running_config), _device_bgp_blocks(running_config, vrf_name)
    slugs = {re.sub(r"[^0-9A-Za-z]", "_", n)
             for n in [*spellings, *(n for inst in instances for n in inst["neighbors"] if is_gone(n))]}
    owned = {f"{kind}-{slug}" for slug in slugs
             for kind in ("PL-EXPORT", "PL-IMPORT", "RM-EXPORT", "RM-IMPORT", "RM-EXPORT-IPV6", "RM-IMPORT-IPV6")}

    lines, redistribute = [], {}
    for family in _BGP_FAMILIES:
        map_lines, redistribute[family] = _redistribute_lines(blocks, instances, family, drop=owned)
        lines += map_lines
    headers = {inst["clause"] for inst in instances}
    lines += _drop_policy_lines(
        [b for b in blocks if b[0] not in headers
         and not (b[0].startswith("route-map ") and b[0].split()[1] in _REDISTRIBUTE_MAPS.values())],
        owned.__contains__)

    for inst in instances:
        gone = [n for n in inst["neighbors"] if is_gone(n)]
        body = [f"no neighbor {n}" for n in gone]
        for family in _BGP_FAMILIES:
            changes = list(redistribute[family].get(inst["clause"], []))
            if gone and family in families:
                changes += [f"no network {l.split()[1]}" for l in inst["unicast"][family] if l.startswith("network ")]
            if changes:
                body += [f"address-family {family} unicast", *changes, "exit-address-family"]
        if body:
            lines += [inst["clause"], *body, "exit"]
    return lines


def _remove_neighbors(container, vrf_name: str, is_gone, spellings: Any, families: Any = ()) -> List[str]:
    """Remove the neighbors `is_gone(ip)` accepts from the device's BGP,
    with the route-maps, prefix-lists and pool routes only they use, and
    the networks of `families`. `spellings` are the neighbors as the client
    wrote them (pool objects are named after that). Returns the neighbors
    removed; BgpFrrError when one is still there."""
    running = read_bgp_running_config(container)
    instances = _device_bgp_blocks(running, vrf_name)
    if not instances:
        _require_bgpd(container)
    spellings = [str(s).strip() for s in spellings if s]
    lines = _neighbor_removal_lines(running, vrf_name, is_gone, spellings, families)
    if lines:
        apply_bgp_lines(container, lines)
        left = _neighbor_removal_lines(read_bgp_running_config(container), vrf_name, is_gone, spellings, families)
        if left:
            raise BgpFrrError(f"FRR still has it after `{next((l for l in left if l.startswith('no ')), left[0])}`")
    return [n for inst in instances for n in inst["neighbors"] if is_gone(n)]


def remove_bgp_families_from_frr(container, vrf_name: str, families: List[str],
                                 spellings: Any = ()) -> List[str]:
    """Remove every neighbor of `families`, and the networks advertised
    there; the other family is not touched. See _remove_neighbors."""
    return _remove_neighbors(container, vrf_name, lambda n: _neighbor_family(n) in families,
                             [s for s in spellings if _neighbor_family(str(s)) in families], families)


def remove_bgp_neighbors_from_frr(container, vrf_name: str, neighbors: Any, spellings: Any = ()) -> List[str]:
    """Remove these neighbors; see _remove_neighbors."""
    gone = set(split_bgp_neighbors(neighbors))
    return _remove_neighbors(container, vrf_name, gone.__contains__, spellings)


def _neighbors_with_inbound_map(container, vrf_name: str, asn: Any) -> set:
    """{(ipv4|ipv6, neighbor)} that have an inbound route-map in FRR. Empty
    when the running config cannot be read, or has another AS: that instance
    goes away with its neighbors."""
    try:
        running = read_bgp_running_config(container)
    except Exception as exc:
        logging.warning(f"[BGP] Could not read the inbound route-maps in use: {exc}")
        return set()
    defined = {header.split()[1] for header, _lines in _bgp_blocks(running) if header.startswith("route-map ")}
    bound = set()
    for inst in _device_bgp_blocks(running, vrf_name):
        if inst["vrf"] != (vrf_name or "") or inst["asn"] != str(asn):
            continue
        for family, lines in inst["unicast"].items():
            for words in (line.split() for line in lines):
                if len(words) == 5 and words[2] == "route-map" and words[4] == "in" and words[3] in defined:
                    bound.add((family, words[1]))
    return bound


_LAST_ERROR = _threading.local()     # why the last call on this thread failed, as in utils/ospf.py


def _note_bgp_error(reason) -> bool:
    text = docker_reason(reason)
    said = [line.strip() for line in str(reason).splitlines() if "%" in line]
    _LAST_ERROR.reason = f"FRR refused the configuration: {said[0][said[0].index('%'):][:200]}" if said else text
    return False


def pop_bgp_error() -> str:
    reason, _LAST_ERROR.reason = getattr(_LAST_ERROR, "reason", ""), ""
    return reason


def configure_bgp_for_device(device_id: str, bgp_config: Dict, ipv4: str = None, ipv6: str = None, device_name: str = None) -> bool:
    """
    Configure BGP for a device in FRR container.
    This function configures the full BGP setup including router bgp, router-id, neighbors, and address families.
    
    Args:
        device_id: Device identifier
        bgp_config: Full BGP configuration dictionary
        ipv4: Device IPv4 address (optional, for network advertisement)
        ipv6: Device IPv6 address (optional)
        device_name: Device name (optional)
    
    Returns:
        True if successful, False otherwise
    """
    pop_bgp_error()
    try:
        if not DOCKER_FRR_AVAILABLE:
            logging.error("[BGP] Docker FRR not available, cannot configure BGP")
            return _note_bgp_error("Docker is not available on the server")
        
        from utils.frr_docker import FRRDockerManager
        frr_manager = FRRDockerManager()
        container_name = frr_manager._get_container_name(device_id, device_name)
        container = frr_manager.client.containers.get(container_name)
        
        # Get router-id (must be loopback IPv4)
        # First, try to get loopback IPv4/IPv6 and interface IPv4/IPv6 from database
        loopback_ipv4 = None
        loopback_ipv6 = None
        device_data = None
        try:
            from utils.device_database import DeviceDatabase
            device_db = DeviceDatabase()
            device_data = device_db.get_device(device_id) if device_id else None
            if device_data:
                loopback_ipv4 = device_data.get('loopback_ipv4')
                if loopback_ipv4 and loopback_ipv4.strip():
                    loopback_ipv4 = loopback_ipv4.strip().split('/')[0]
                loopback_ipv6 = device_data.get('loopback_ipv6')
                if loopback_ipv6 and loopback_ipv6.strip():
                    loopback_ipv6 = loopback_ipv6.strip().split('/')[0]
                # Also get interface IPv4/IPv6 from database if not provided
                # (v0.5.428: a DHCP client's has its mask already)
                def _with_mask(address, mask):
                    address = (address or '').strip()
                    return address if not address or '/' in address else f"{address}/{str(mask).strip()}"

                if not ipv4:
                    ipv4 = _with_mask(device_data.get('ipv4_address'), device_data.get('ipv4_mask') or '24')
                if not ipv6:
                    ipv6 = _with_mask(device_data.get('ipv6_address'), device_data.get('ipv6_mask') or '64')
        except Exception as e:
            logging.warning(f"[BGP] Could not retrieve device data from database: {e}")
        
        # v0.5.428: an address family the client deleted
        # (`_removed_address_families`) goes from FRR whichever families
        # are being applied, and is not configured again below.
        removed_families = bgp_removed_families(bgp_config)
        if removed_families:
            vrf_name = frr_manager.vrf_name_for_device(device_id) or ""
            remove_bgp_families_from_frr(
                container, vrf_name, removed_families,
                bgp_config_neighbor_names(bgp_config)
                + bgp_config_neighbor_names((device_data or {}).get("bgp_config")))
            bgp_config = bgp_config_without_families(bgp_config, removed_families)
            if not bgp_config_neighbors(bgp_config):
                # Nothing to configure. (FRR may still have the other
                # family: a partial apply does not mention it.)
                if not (bgp_instance_in_frr(container, vrf_name) or {}).get("neighbors"):
                    logging.info(f"[BGP] No BGP neighbor left for device {device_id}, removing BGP")
                    remove_bgp_from_frr(container, device_id, vrf_name)
                return True

        # Router ID must be loopback IPv4
        if loopback_ipv4:
            router_id = loopback_ipv4
            logging.info(f"[BGP] Using loopback IPv4 {router_id} as router-id")
        else:
            # Fallback to interface IPv4 if loopback not available
            if ipv4:
                router_id = ipv4.split('/')[0]
                logging.warning(f"[BGP] Loopback IPv4 not found, using interface IPv4 {router_id} as router-id (fallback)")
            else:
                router_id = "192.168.0.2"
                logging.warning(f"[BGP] No IPv4 available, using default router-id {router_id}")
        
        # Build BGP configuration commands
        local_as = bgp_config.get('bgp_asn', 65000)
        neighbor_as = bgp_config.get('bgp_remote_asn', 65001)
        keepalive = bgp_config.get('bgp_keepalive', 30)
        hold_time = bgp_config.get('bgp_hold_time', 90)
        
        # Detect iBGP vs eBGP from BGP config mode
        # Check if mode is explicitly set to iBGP, or if local_as == neighbor_as
        bgp_mode = bgp_config.get('mode', 'eBGP')
        is_ibgp = (bgp_mode.upper() == 'IBGP' or str(local_as) == str(neighbor_as))
        vxlan_config = None
        
        if is_ibgp:
            # For iBGP, ensure neighbor_as matches local_as
            neighbor_as = local_as
            logging.info(f"[BGP] Configuring iBGP session (ASN={local_as})")
        else:
            logging.info(f"[BGP] Configuring eBGP session (local_as={local_as}, neighbor_as={neighbor_as})")
        
        # Get VXLAN config for EVPN configuration (if needed)
        try:
            from utils.device_database import DeviceDatabase
            device_db = DeviceDatabase()
            device_data = device_db.get_device(device_id) if device_id else None
            if device_data:
                vxlan_config_raw = device_data.get('vxlan_config')
                if vxlan_config_raw:
                    import json
                    if isinstance(vxlan_config_raw, str):
                        try:
                            vxlan_config = json.loads(vxlan_config_raw) if vxlan_config_raw else {}
                        except Exception:
                            vxlan_config = {}
                    else:
                        vxlan_config = vxlan_config_raw or {}
        except Exception as e:
            logging.debug(f"[BGP] Could not check VXLAN config: {e}")
        
        # Build the VRF-aware `router bgp` clause. The device's interface
        # (vlanN / bare NIC) is moved into a per-device VRF by
        # FRRDockerManager.start_frr_container so multiple devices on the
        # same NIC don't collide on protocol sockets. ALL of this device's
        # BGP config (router-id, networks, neighbors, address-families)
        # MUST live under `router bgp <asn> vrf <name>` — otherwise it
        # lands in the default VRF, where the device's interface IP isn't
        # present, so `update-source` can't bind and the session sticks in
        # Active/Connect forever. (Live bug on svl-hp-ai-srv02 v0.2.19:
        # the full config went to the default VRF while the interface sat
        # in vrf-<id>, leaving two half-built BGP instances, neither able
        # to peer.) Mirror the detection in _bgp_neighbor_context().
        router_clause = f"router bgp {local_as}"
        try:
            vrf_name = frr_manager.vrf_name_for_device(device_id)
            if vrf_name:
                _chk = subprocess.run(
                    ["ip", "-o", "link", "show", vrf_name],
                    capture_output=True, text=True, timeout=2,
                )
                if _chk.returncode == 0 and (_chk.stdout or "").strip():
                    router_clause = f"router bgp {local_as} vrf {vrf_name}"
                    logging.info(f"[BGP] Configuring under device VRF: {router_clause}")
        except Exception as _vrf_exc:
            logging.warning(f"[BGP] VRF detection failed, using default VRF: {_vrf_exc}")

        # v0.5.428: inbound permit-all for every neighbor/AF below, so an
        # eBGP neighbor with no route pools doesn't discard every
        # received route under FRR's ebgp-requires-policy. Defined in
        # config node before `router bgp`. See
        # utils.frr_docker.BGP_INBOUND_PERMIT_ALL_RM.
        from utils.frr_docker import (
            bgp_inbound_permit_all_rm_lines,
            bgp_inbound_permit_all_neighbor_line,
        )

        vtysh_commands = [
            "configure terminal",
            *bgp_inbound_permit_all_rm_lines(),
            router_clause,
            f"bgp router-id {router_id}",
            "bgp log-neighbor-changes",
            "bgp graceful-restart",
        ]
        
        # Note: Interface IP addresses (IPv4/IPv6) are configured via frr.conf.template
        # when the container is created, not via vtysh commands here
        
        # Configure IPv4 BGP if enabled.
        # v0.5.428: the field may hold several neighbors ("a,b"). FRR takes
        # one address per line; the whole list in one line was rejected
        # ("% Create the peer-group or interface first") and with it the
        # configure request.
        neighbors_ipv4 = split_bgp_neighbors(bgp_config.get('bgp_neighbor_ipv4'))
        neighbor_ipv4 = ", ".join(neighbors_ipv4)
        # Check use_loopback_ip flag FIRST - if True, ignore bgp_update_source_ipv4 from config
        use_loopback_ip = bgp_config.get('use_loopback_ip', False)
        logging.info(f"[BGP] use_loopback_ip={use_loopback_ip}, loopback_ipv4={loopback_ipv4}, bgp_update_source_ipv4={bgp_config.get('bgp_update_source_ipv4')}")
        
        if use_loopback_ip and loopback_ipv4:
            # Use loopback IP if flag is set and loopback is available (ignore bgp_update_source_ipv4 from config)
            update_source_ipv4 = loopback_ipv4
            logging.info(f"[BGP] Using loopback IPv4 {update_source_ipv4} as update-source (use_loopback_ip=True)")
        else:
            # Get update_source_ipv4 from config, or derive from interface IP
            update_source_ipv4 = bgp_update_source(bgp_config, 'ipv4', device_id, ipv4, loopback_ipv4)
            if not update_source_ipv4:
                if ipv4:
                    # Default: use interface IP
                    update_source_ipv4 = ipv4.split('/')[0]
                    logging.info(f"[BGP] Using interface IPv4 {update_source_ipv4} as update-source (default)")
                else:
                    logging.warning(f"[BGP] No update-source IPv4 available (use_loopback_ip=False, no bgp_update_source_ipv4, no ipv4)")
        
        # Log IPv4 BGP configuration attempt
        if neighbor_ipv4:
            logging.info(f"[BGP] IPv4 BGP neighbor: {neighbor_ipv4}, update_source_ipv4: {update_source_ipv4}, ipv4 parameter: {ipv4}")
            if not update_source_ipv4:
                logging.warning(f"[BGP] Cannot configure IPv4 BGP for {device_id}: update_source_ipv4 is None (neighbor={neighbor_ipv4}, ipv4={ipv4})")
        
        if neighbor_ipv4 and update_source_ipv4:
            logging.info(f"[BGP] Configuring IPv4 BGP neighbor {neighbor_ipv4} with update-source {update_source_ipv4}")
            for _nbr in neighbors_ipv4:
                vtysh_commands.extend([
                    f"neighbor {_nbr} remote-as {neighbor_as}",
                    f"neighbor {_nbr} update-source {update_source_ipv4}",
                    f"neighbor {_nbr} timers {keepalive} {hold_time}",
                    f"neighbor {_nbr} timers connect {CONNECT_RETRY}",
                ])
        
        # Configure IPv6 BGP if enabled
        neighbors_ipv6 = split_bgp_neighbors(bgp_config.get('bgp_neighbor_ipv6'))
        neighbor_ipv6 = ", ".join(neighbors_ipv6)
        # Check use_loopback_ip flag FIRST - if True, ignore bgp_update_source_ipv6 from config
        # (use_loopback_ip already retrieved above)
        
        if use_loopback_ip and loopback_ipv6:
            # Use loopback IP if flag is set and loopback is available (ignore bgp_update_source_ipv6 from config)
            update_source_ipv6 = loopback_ipv6
            logging.info(f"[BGP] Using loopback IPv6 {update_source_ipv6} as update-source (use_loopback_ip=True)")
        else:
            # Get update_source_ipv6 from config, or derive from interface IP
            update_source_ipv6 = bgp_update_source(bgp_config, 'ipv6', device_id, ipv6, loopback_ipv6)
            if not update_source_ipv6:
                if ipv6:
                    # Default: use interface IP
                    update_source_ipv6 = ipv6.split('/')[0]
                    logging.info(f"[BGP] Using interface IPv6 {update_source_ipv6} as update-source (default)")
                else:
                    logging.warning(f"[BGP] No update-source IPv6 available (use_loopback_ip=False, no bgp_update_source_ipv6, no ipv6)")
        
        # Log IPv6 BGP configuration attempt
        if neighbor_ipv6:
            logging.info(f"[BGP] IPv6 BGP neighbor: {neighbor_ipv6}, update_source_ipv6: {update_source_ipv6}, ipv6 parameter: {ipv6}")
            if not update_source_ipv6:
                logging.warning(f"[BGP] Cannot configure IPv6 BGP for {device_id}: update_source_ipv6 is None (neighbor={neighbor_ipv6}, ipv6={ipv6})")
        
        if neighbor_ipv6 and update_source_ipv6:
            logging.info(f"[BGP] Configuring IPv6 BGP neighbor {neighbor_ipv6} with update-source {update_source_ipv6}")
            for _nbr in neighbors_ipv6:
                vtysh_commands.extend([
                    f"neighbor {_nbr} remote-as {neighbor_as}",
                    f"neighbor {_nbr} update-source {update_source_ipv6}",
                    f"neighbor {_nbr} timers {keepalive} {hold_time}",
                    f"neighbor {_nbr} timers connect {CONNECT_RETRY}",
                ])
        
        # Check if any BGP neighbors were configured
        if not neighbor_ipv4 and not neighbor_ipv6:
            logging.warning(f"[BGP] No BGP neighbors configured for device {device_id}")
            return _note_bgp_error("the BGP settings name no neighbor")
        
        # v0.5.428: a neighbor keeps the inbound route-map it has, e.g. the
        # RM-IMPORT-<slug> of its route pools: a partial apply also comes
        # through here for the address family that is not being applied, and
        # nothing would bind that map again.
        _has_inbound = _neighbors_with_inbound_map(
            container, frr_manager.vrf_name_for_device(device_id) or "", local_as)

        def _inbound_policy(family, neighbors):
            return [bgp_inbound_permit_all_neighbor_line(n) for n in neighbors if (family, n) not in _has_inbound]

        # Configure IPv4 address family if IPv4 neighbor exists
        if neighbor_ipv4:
            logging.info(f"[BGP] Configuring IPv4 address family for neighbor {neighbor_ipv4}")
            vtysh_commands.append("address-family ipv4 unicast")
            for _nbr in neighbors_ipv4:
                vtysh_commands.extend([
                    f"neighbor {_nbr} activate",
                    # v0.5.428: inbound policy (route-pool configure swaps
                    # in RM-IMPORT-<slug>; outbound untouched).
                    *_inbound_policy("ipv4", [_nbr]),
                ])

            # For iBGP, add next-hop-self to ensure routes are advertised with local router-id as next-hop
            if is_ibgp:
                vtysh_commands.extend(f"neighbor {_nbr} next-hop-self" for _nbr in neighbors_ipv4)
                logging.info(f"[BGP iBGP] Added next-hop-self for IPv4 neighbor {neighbor_ipv4}")
            
            # Add network advertisement if IPv4 network is available
            if ipv4:
                # Extract network from IP/mask (e.g., 192.168.0.2/24 -> 192.168.0.0/24)
                ip_addr = ipv4.split('/')[0]
                mask = ipv4.split('/')[1] if '/' in ipv4 else '24'
                # Convert to network address
                import ipaddress
                try:
                    network = ipaddress.IPv4Network(f"{ip_addr}/{mask}", strict=False)
                    vtysh_commands.append(f"network {network}")
                    logging.info(f"[BGP] Advertising IPv4 network {network}")
                except Exception as e:
                    logging.warning(f"[BGP] Failed to calculate IPv4 network for {ipv4}: {e}")
            
            vtysh_commands.append("exit-address-family")
        
        # Configure IPv6 address family if IPv6 neighbor exists
        if neighbor_ipv6:
            logging.info(f"[BGP] Configuring IPv6 address family for neighbor {neighbor_ipv6}")
            vtysh_commands.append("address-family ipv6 unicast")
            for _nbr in neighbors_ipv6:
                vtysh_commands.extend([
                    f"neighbor {_nbr} activate",
                    # v0.5.428: inbound policy — see the IPv4 block above.
                    *_inbound_policy("ipv6", [_nbr]),
                ])

            # For iBGP, add next-hop-self to ensure routes are advertised with local router-id as next-hop
            if is_ibgp:
                vtysh_commands.extend(f"neighbor {_nbr} next-hop-self" for _nbr in neighbors_ipv6)
                logging.info(f"[BGP iBGP] Added next-hop-self for IPv6 neighbor {neighbor_ipv6}")
            
            # Add network advertisement if IPv6 network is available
            if ipv6:
                # Extract network from IP/mask (e.g., 2001:db8::2/64 -> 2001:db8::/64)
                ip_addr = ipv6.split('/')[0]
                mask = ipv6.split('/')[1] if '/' in ipv6 else '64'
                # Convert to network address
                import ipaddress
                try:
                    network = ipaddress.IPv6Network(f"{ip_addr}/{mask}", strict=False)
                    vtysh_commands.append(f"network {network}")
                    logging.info(f"[BGP] Advertising IPv6 network {network}")
                except Exception as e:
                    logging.warning(f"[BGP] Failed to calculate IPv6 network for {ipv6}: {e}")

            vtysh_commands.append("exit-address-family")

            # v0.5.428: `neighbor <v6> remote-as` above also activated the
            # IPv6 neighbor in ipv4 unicast (FRR's default `bgp default
            # ipv4-unicast`). Give that AF the inbound permit-all too, or a
            # DUT negotiating IPv4 unicast on this session has every IPv4
            # route discarded. Activation (and so outbound) is unchanged.
            vtysh_commands.extend([
                "address-family ipv4 unicast",
                *_inbound_policy("ipv4", neighbors_ipv6),
                "exit-address-family",
            ])

        # Configure BGP EVPN if VXLAN is enabled
        # Reuse vxlan_config from earlier iBGP detection if available
        if vxlan_config:
            # Handle both old format (single tunnel) and new format (multiple tunnels)
            tunnels = []
            if isinstance(vxlan_config, dict) and "tunnels" in vxlan_config:
                # New format: multiple tunnels
                tunnels = vxlan_config.get("tunnels", [])
                logging.info(f"[BGP EVPN] Found {len(tunnels)} VXLAN tunnel(s) in new format")
            else:
                # Old format: single tunnel (check if vni exists at top level)
                if vxlan_config.get('vni'):
                    tunnels = [vxlan_config]
                    logging.info(f"[BGP EVPN] Found 1 VXLAN tunnel in old format")
            
            # Check if we have any valid tunnels
            if tunnels:
                # Get VNI and local IP from first tunnel (all tunnels should use same VTEP IP)
                first_tunnel = tunnels[0]
                vni = first_tunnel.get('vni')
                vxlan_local_ip = first_tunnel.get('local_ip') or loopback_ipv4
                
                if vni and vxlan_local_ip:
                    logging.info(f"[BGP EVPN] Configuring BGP EVPN for VXLAN (VNIs={[t.get('vni') for t in tunnels]}, VTEP={vxlan_local_ip})")
                    
                    # Create a route-map to permit all EVPN routes (required for route advertisement)
                    # FRR has a default export policy that blocks routes unless explicitly permitted
                    # Route-map is created in global config mode (before router bgp)
                    # Find where "router bgp" is in the command list and insert route-map before it
                    router_bgp_index = -1
                    for i, cmd in enumerate(vtysh_commands):
                        if cmd.strip().startswith("router bgp"):
                            router_bgp_index = i
                            break
                    
                    # FRR 8.5 looks a route up in a route-map by its IP prefix. Type-3
                    # routes and MACs without an address have none, and it drops
                    # them both ways, unless it goes through the entries.
                    at = router_bgp_index if router_bgp_index >= 0 else 1
                    vtysh_commands[at:at] = [
                        "route-map PERMIT_ALL_EVPN permit 10", "exit",
                        "no route-map PERMIT_ALL_EVPN optimization"]
                    logging.info(f"[BGP EVPN] Created PERMIT_ALL_EVPN route-map for EVPN route advertisement")
                    
                    # Configure EVPN address-family - SINGLE block with all neighbors and VNIs
                    # CRITICAL: All EVPN configuration must be in ONE address-family block
                    evpn_commands = [
                        "address-family l2vpn evpn",
                        "enable-resolve-overlay-index",  # Enable overlay index resolution for Type-3 routes
                        "advertise-all-vni",  # Advertise all VNIs
                        "advertise-svi-ip",  # Advertise SVI IPs
                    ]
                    
                    # Add route-target import/export for all VNIs (required for Type-3 route generation)
                    # Format: route-target import/export ASN:VNI
                    # Also configure per-VNI advertise-gw-macip and advertise-svi-macip
                    try:
                        local_as_int = int(local_as) if local_as else 65000
                        # Collect unique VNIs from all tunnels
                        unique_vnis = set()
                        for tunnel in tunnels:
                            tunnel_vni = tunnel.get('vni')
                            if tunnel_vni:
                                unique_vnis.add(tunnel_vni)
                        
                        # Add route-targets and per-VNI advertise settings for each unique VNI
                        for tunnel_vni in unique_vnis:
                            rt_value = f"{local_as_int}:{tunnel_vni}"
                            # One of the two numbers must fit into 16 bits. FRR
                            # makes targets of its own, too.
                            if local_as_int <= 0xffff or tunnel_vni <= 0xffff:
                                evpn_commands.extend([
                                    f"route-target import {rt_value}",
                                    f"route-target export {rt_value}",
                                ])
                                logging.info(f"[BGP EVPN] Added route-target import/export {rt_value} for VNI {tunnel_vni}")
                            
                            # Configure per-VNI advertise-default-gw and advertise-svi-ip
                            # These must be configured under each VNI within the EVPN address-family
                            # Note: FRR syntax is "advertise-default-gw" (not "advertise-gw-macip")
                            evpn_commands.extend([
                                f"vni {tunnel_vni}",
                                "advertise-default-gw",  # Advertise default gateway MAC/IP routes
                                "advertise-svi-ip",  # Advertise SVI MAC/IP routes
                                "exit-vni",  # Exit VNI configuration
                            ])
                            logging.info(f"[BGP EVPN] Enabled advertise-default-gw and advertise-svi-ip for VNI {tunnel_vni}")
                    except (ValueError, TypeError) as rt_exc:
                        logging.warning(f"[BGP EVPN] Could not add route-targets: {rt_exc}")
                    
                    # Activate EVPN on IPv4 neighbor (if exists)
                    for _nbr in neighbors_ipv4:
                        evpn_commands.extend([
                            f"neighbor {_nbr} activate",
                            f"neighbor {_nbr} route-map PERMIT_ALL_EVPN out",  # Permit all EVPN routes (outgoing)
                            f"neighbor {_nbr} route-map PERMIT_ALL_EVPN in",  # Permit all EVPN routes (incoming)
                            # Note: By default, FRR uses router-id (VTEP IP) as next-hop for EVPN routes, which is CORRECT
                            # For iBGP, this is especially important as it ensures the VTEP IP is used as next-hop
                        ])
                        logging.info(f"[BGP EVPN] Will activate EVPN on IPv4 neighbor {_nbr} with route-map (in/out)")
                    
                    # Activate EVPN on IPv6 neighbor (if exists)
                    for _nbr in neighbors_ipv6:
                        evpn_commands.extend([
                            f"neighbor {_nbr} activate",
                            f"neighbor {_nbr} route-map PERMIT_ALL_EVPN out",  # Permit all EVPN routes (outgoing)
                            f"neighbor {_nbr} route-map PERMIT_ALL_EVPN in",  # Permit all EVPN routes (incoming)
                            # Note: By default, FRR uses router-id (VTEP IP) as next-hop for EVPN routes, which is CORRECT
                            # For iBGP, this is especially important as it ensures the VTEP IP is used as next-hop
                        ])
                        logging.info(f"[BGP EVPN] Will activate EVPN on IPv6 neighbor {_nbr} with route-map (in/out)")
                    
                    evpn_commands.append("exit-address-family")
                    
                    # Add EVPN commands to the main command list (after IPv4/IPv6 address families)
                    vtysh_commands.extend(evpn_commands)
                    logging.info(f"[BGP EVPN] Configured EVPN address-family with VNIs {list(unique_vnis)} for iBGP advertisement (Type-2 and Type-3 routes)")
                else:
                    logging.warning(f"[BGP EVPN] VXLAN config found but missing required fields: vni={vni}, vxlan_local_ip={vxlan_local_ip}")
            else:
                logging.debug(f"[BGP EVPN] VXLAN config found but no valid tunnels detected")
        
        vtysh_commands.extend([
            "exit",
            "exit",
        ])
        
        # Execute commands using here-doc to maintain context
        logging.info(f"[BGP] Configuring BGP for device {device_id} in container {container_name}")
        result = execute_vtysh_command(device_id, vtysh_commands, device_name=device_name)
        
        if result.exit_code == 0:
            logging.info(f"[BGP] ✅ Successfully configured BGP for device {device_id} in container {container_name}")
            if "advertise-all-vni" in vtysh_commands:
                # A session that is up keeps what the route-map did before
                in_vrf = router_clause.partition(" vrf ")[2]
                _exec_vtysh_lines(container, [
                    f"clear bgp {f'vrf {in_vrf} ' if in_vrf else ''}l2vpn evpn * soft"])
            return True
        else:
            output_str = result.output.decode('utf-8') if isinstance(result.output, bytes) else str(result.output)
            logging.error(f"[BGP] BGP configuration failed in container {container_name}: {output_str}")
            return _note_bgp_error(output_str)
            
    except Exception as e:
        logging.error(f"[BGP] Failed to configure BGP for device {device_id}: {e}")
        import traceback
        logging.error(f"[BGP] Traceback: {traceback.format_exc()}")
        return _note_bgp_error(e)


def get_bgp_route_statistics() -> Dict[str, Any]:
    """Get BGP route statistics across every running device container.

    Previously this queried host system FRR via vtysh — meaningless in
    our docker-per-device deployment. Now: enumerate every running
    container that matches our managed prefix, run
    `show bgp vrf <name> summary` inside it, and aggregate. The
    advertised_routes field still reflects this module's local tracker.
    """
    if not DOCKER_FRR_AVAILABLE:
        return {"error": "Docker FRR not available"}
    try:
        from utils.frr_docker import list_all_containers, FRRDockerManager
        from utils.frr_docker import _bgp_vtysh_scope  # vrf <name> | vrf all
        frr_mgr = FRRDockerManager()

        neighbors = []
        router_id = "Unknown"
        for entry in list_all_containers():
            if entry.get("status") != "running":
                continue
            device_id = entry.get("device_id") or ""
            try:
                container = frr_mgr.client.containers.get(entry["name"])
            except Exception:
                continue
            scope = _bgp_vtysh_scope(device_id)
            try:
                r = container.exec_run(f"vtysh -c 'show bgp {scope} summary'")
                out = r.output.decode("utf-8", errors="ignore") if isinstance(r.output, bytes) else str(r.output or "")
            except Exception:
                continue
            for line in out.splitlines():
                if "BGP router identifier" in line and router_id == "Unknown":
                    parts = line.split()
                    if parts:
                        router_id = parts[-1]
                    continue
                parts = line.split()
                if len(parts) >= 10 and (parts[0].count(".") == 3 or ":" in parts[0]):
                    neighbors.append({
                        "device_id": device_id,
                        "neighbor": parts[0],
                        "as": parts[2],
                        "state": parts[9] if len(parts) > 9 else "Unknown",
                        "prefixes": parts[10] if len(parts) > 10 else "0",
                    })

        return {
            "router_id": router_id,
            "neighbors": neighbors,
            "total_routes": sum(len(v) for v in BGP_ROUTES.values()),
            "advertised_routes": BGP_ROUTES,
        }
    except Exception as e:
        logging.error(f"[BGP] Failed to get route statistics: {e}")
        return {"error": f"Failed to get statistics: {e}"}
