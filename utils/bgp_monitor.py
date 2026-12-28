"""
BGP Status Monitoring System for OSTG
Multi-threaded BGP status monitoring with database updates
"""

import threading
import time
import logging
import requests
from collections import defaultdict
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any
from concurrent.futures import ThreadPoolExecutor, as_completed
import queue

from utils import own_calls

# Configure logging
logger = logging.getLogger(__name__)

# v0.5.264 (audit BGP-F2 + BGP-F3): sibling of v0.5.262 ARP fixes.
# Serialize per-device DB writes and dedup log_device_event by
# transition. `_update_device_bgp_status` runs a 4-write sequence
# (statistics, devices row, event log, state transition) on
# separate connections; a concurrent writer (monitor pass +
# on-demand refresh / manual-override toggle) can interleave and
# produce torn state. Event log unconditionally per-poll at 10s×
# 100 devices was ~864k rows/day.
_BGP_WRITE_LOCKS: Dict[str, threading.Lock] = defaultdict(threading.Lock)
_BGP_WRITE_LOCKS_META_LOCK = threading.Lock()
_LAST_BGP_STATE_LOGGED: Dict[str, str] = {}
_LAST_BGP_STATE_LOGGED_LOCK = threading.Lock()


# v0.5.381 (audit monitor U1): purge per-device caches when a
# device is removed. Same pattern as ARP/OSPF/ISIS/DHCP.
def on_device_deleted(device_id: str) -> None:
    """Drop per-device caches. Called by remove_device."""
    try:
        with _LAST_BGP_STATE_LOGGED_LOCK:
            _LAST_BGP_STATE_LOGGED.pop(device_id, None)
    except Exception:
        pass
    try:
        with _BGP_WRITE_LOCKS_META_LOCK:
            _BGP_WRITE_LOCKS.pop(device_id, None)
    except Exception:
        pass


def _bgp_write_lock_for(device_id: str) -> threading.Lock:
    with _BGP_WRITE_LOCKS_META_LOCK:
        return _BGP_WRITE_LOCKS[device_id]

def _default_self_url():
    """Same as utils.arp_monitor._default_self_url — keeps the BGP
    monitor's default in sync with the actual netgen-server port,
    reading NETGEN_SERVER_PORT (default 5050)."""
    import os as _os
    port = (_os.environ.get("NETGEN_SERVER_PORT")
            or _os.environ.get("OSTG_SERVER_PORT")
            or "5050")
    try:
        port = int(port)
    except (TypeError, ValueError):
        port = 5050
    return f"http://localhost:{port}"


class BGPStatusMonitor:
    """Multi-threaded BGP status monitoring system"""

    def __init__(self, device_db, server_url: str = None,
                 check_interval: int = 30, max_workers: int = 5):
        if not server_url:
            server_url = _default_self_url()
        """
        Initialize BGP status monitor.
        
        Args:
            device_db: DeviceDatabase instance
            server_url: OSTG server URL
            check_interval: Interval between BGP status checks (seconds)
            max_workers: Maximum number of worker threads
        """
        self.device_db = device_db
        self.server_url = server_url
        self.check_interval = check_interval
        self.max_workers = max_workers
        self.is_running = False
        self.monitor_thread = None
        self.stop_event = threading.Event()
        self.status_queue = queue.Queue()
        
        logger.info(f"[BGP MONITOR] Initialized with interval={check_interval}s, workers={max_workers}")
    
    def start(self):
        """Start the BGP status monitoring thread."""
        if self.is_running:
            logger.warning("[BGP MONITOR] Monitor is already running")
            return
        
        self.is_running = True
        self.stop_event.clear()
        self.monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self.monitor_thread.start()
        logger.info("[BGP MONITOR] Started BGP status monitoring")
    
    def stop(self):
        """Stop the BGP status monitoring thread."""
        if not self.is_running:
            logger.warning("[BGP MONITOR] Monitor is not running")
            return
        
        self.is_running = False
        self.stop_event.set()
        
        if self.monitor_thread and self.monitor_thread.is_alive():
            self.monitor_thread.join(timeout=5)
        
        logger.info("[BGP MONITOR] Stopped BGP status monitoring")
    
    def _monitor_loop(self):
        """Main monitoring loop."""
        logger.info("[BGP MONITOR] Monitoring loop started")

        # Startup settle — see same pattern in utils/arp_monitor.py.
        # Avoid spamming ERROR-level "Connection refused" while Flask
        # is still coming up on :5050 inside the same process.
        if self.stop_event.wait(5):
            return
        self._startup_window_until = time.monotonic() + 25

        while not self.stop_event.is_set():
            # v0.5.381 (audit monitor U5): capture tick start so we
            # subtract elapsed exec time from the sleep. Pre-fix,
            # `wait(check_interval)` slept `check_interval` after
            # the tick regardless of how long the tick took, so a
            # 100-device pass taking 6s + a 10s interval = 16s
            # effective cycle. Under load the monitor never caught
            # up. Now: cycle length stays close to check_interval.
            _tick_start = time.monotonic()
            try:
                # Get all devices with BGP protocol
                devices = self._get_bgp_devices()

                if devices:
                    logger.info(f"[BGP MONITOR] Checking BGP status for {len(devices)} devices")
                    self._check_bgp_status_batch(devices)
                else:
                    logger.debug("[BGP MONITOR] No BGP devices found")

                # Wait for next check interval — drift-corrected.
                _elapsed = time.monotonic() - _tick_start
                _remaining = max(0.1, self.check_interval - _elapsed)
                if self.stop_event.wait(_remaining):
                    break

            except Exception as e:
                logger.error(f"[BGP MONITOR] Error in monitoring loop: {e}")
                # Continue monitoring even if there's an error
                if self.stop_event.wait(5):  # Wait 5 seconds before retrying
                    break

        logger.info("[BGP MONITOR] Monitoring loop ended")
    
    def _get_bgp_devices(self) -> List[Dict[str, Any]]:
        """Get all devices that have BGP protocol enabled."""
        try:
            devices = self.device_db.get_all_devices()
            bgp_devices = []
            
            for device in devices:
                protocols = device.get('protocols', [])
                if 'BGP' in protocols and device.get('status') == 'Running':
                    bgp_devices.append(device)
            
            return bgp_devices
            
        except Exception as e:
            logger.error(f"[BGP MONITOR] Error getting BGP devices: {e}")
            return []
    
    def _check_bgp_status_batch(self, devices: List[Dict[str, Any]]):
        """Check BGP status for multiple devices in parallel."""
        try:
            with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
                # Submit all BGP status check tasks
                future_to_device = {
                    executor.submit(self._check_single_device_bgp_status, device): device 
                    for device in devices
                }
                
                # Process completed tasks
                for future in as_completed(future_to_device):
                    device = future_to_device[future]
                    try:
                        bgp_status = future.result()
                        if bgp_status:
                            logger.info(f"[BGP MONITOR] Got BGP status for device {device['device_id']}: established={bgp_status.get('bgp_established')}, ipv4={bgp_status.get('bgp_ipv4_established')}, ipv6={bgp_status.get('bgp_ipv6_established')}")
                            self._update_device_bgp_status(device['device_id'], bgp_status)
                        else:
                            logger.warning(f"[BGP MONITOR] No BGP status returned for device {device['device_id']}")
                    except Exception as e:
                        logger.error(f"[BGP MONITOR] Error checking BGP status for device {device['device_id']}: {e}")
                        import traceback
                        logger.error(f"[BGP MONITOR] Traceback: {traceback.format_exc()}")
                        
        except Exception as e:
            logger.error(f"[BGP MONITOR] Error in batch BGP status check: {e}")
    
    def _check_single_device_bgp_status(self, device: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Check BGP status for a single device."""
        device_id = device['device_id']

        try:
            # Call the server's BGP status API
            response = own_calls.get(
                f"{self.server_url}/api/bgp/status/{device_id}",
                timeout=10
            )

            if response.status_code == 200:
                data = response.json()
                neighbors = data.get('neighbors', [])

                # v0.5.264 (audit BGP-F1): parity with OSPF's v0.5.206
                # container-missing → synthesize Down. Pre-fix, when
                # `get_bgp_status` caught `docker.errors.NotFound` it
                # returned `{"status":"error"}`; the endpoint saw
                # `status != 'success'`, kept `neighbors_data=[]` and
                # returned 200 with `bgp_state="Unknown"`. The monitor
                # then wrote Unknown to the DB unchanged — a device
                # whose FRR container was removed sat at
                # `bgp_state=Unknown` forever, hiding the "container
                # gone" transition. Detect the pattern here and
                # promote it to a Down synth so the DB reflects
                # reality.
                _inner = data.get('bgp_status') or {}
                _container_missing = (
                    _inner.get('status') == 'error'
                    and not neighbors
                )
                if _container_missing:
                    logger.info(
                        f"[BGP MONITOR] Device {device_id} container missing "
                        f"— synthesizing Down status to clear stale DB"
                    )
                    return {
                        'bgp_established': False,
                        'bgp_ipv4_established': False,
                        'bgp_ipv6_established': False,
                        'bgp_ipv4_state': 'Down',
                        'bgp_ipv6_state': 'Down',
                        'bgp_state': 'Down',
                        'bgp_neighbors': [],
                        'last_check': datetime.now(timezone.utc).isoformat(),
                        'total_neighbors': 0,
                    }

                # Determine overall BGP status and separate IPv4/IPv6 status.
                # v0.5.264 (audit BGP-F8): use a fixed state RANKING
                # rather than "last-neighbor wins". Pre-fix, when no
                # neighbor was Established, `bgp_state` was assigned
                # the LAST iterated neighbor's state — arbitrary
                # from vtysh output order, so a flapping peer could
                # flip the top-level `bgp_state` between Idle /
                # Connect / Active even when the fabric hadn't
                # changed. Rank: Established > Active/OpenSent/
                # OpenConfirm > Connect > Idle > everything else.
                _STATE_RANK = {
                    "Established": 0,
                    "OpenConfirm": 1, "OpenSent": 2, "Active": 3,
                    "Connect": 4, "Idle": 5,
                }
                _best_rank = 99
                _best_state = "Unknown"

                bgp_established = False
                bgp_ipv4_established = False
                bgp_ipv6_established = False
                bgp_ipv4_state = "Unknown"
                bgp_ipv6_state = "Unknown"
                bgp_neighbors = []

                for neighbor in neighbors:
                    neighbor_ip = neighbor.get('neighbor_ip', '')
                    neighbor_state = neighbor.get('state', 'Unknown')

                    neighbor_status = {
                        'neighbor_ip': neighbor_ip,
                        'neighbor_as': neighbor.get('neighbor_as'),
                        'state': neighbor_state,
                        'uptime': neighbor.get('uptime'),
                        'prefixes_received': neighbor.get('prefixes_received'),
                        'prefixes_sent': neighbor.get('prefixes_sent'),
                    }
                    bgp_neighbors.append(neighbor_status)

                    # Determine if this is IPv4 or IPv6 based on IP address
                    is_ipv6 = ':' in neighbor_ip

                    if neighbor_state == 'Established':
                        bgp_established = True
                        if is_ipv6:
                            bgp_ipv6_established = True
                            bgp_ipv6_state = "Established"
                        else:
                            bgp_ipv4_established = True
                            bgp_ipv4_state = "Established"
                    else:
                        # Set protocol-specific state if not established
                        if is_ipv6:
                            bgp_ipv6_state = neighbor_state
                        else:
                            bgp_ipv4_state = neighbor_state

                    # Rank this neighbor's state against the best-so-far.
                    _rank = _STATE_RANK.get(neighbor_state, 90)
                    if _rank < _best_rank:
                        _best_rank = _rank
                        _best_state = neighbor_state

                # Overall bgp_state = best-ranked observed state
                # (Established wins; otherwise the highest peer
                # progress); "Unknown" only if no neighbors listed.
                bgp_state = _best_state if bgp_neighbors else "Unknown"

                return {
                    'bgp_established': bgp_established,
                    'bgp_ipv4_established': bgp_ipv4_established,
                    'bgp_ipv6_established': bgp_ipv6_established,
                    'bgp_ipv4_state': bgp_ipv4_state,
                    'bgp_ipv6_state': bgp_ipv6_state,
                    'bgp_state': bgp_state,
                    'bgp_neighbors': bgp_neighbors,
                    'last_check': datetime.now(timezone.utc).isoformat(),
                    'total_neighbors': len(neighbors)
                }
            else:
                logger.warning(f"[BGP MONITOR] Failed to get BGP status for device {device_id}: {response.status_code}")
                return None
                
        except requests.exceptions.RequestException as e:
            is_startup_blip = (
                isinstance(e, requests.exceptions.ConnectionError)
                and time.monotonic() < getattr(self, "_startup_window_until", 0)
            )
            if is_startup_blip:
                logger.debug(f"[BGP MONITOR] startup-window connection-refused for {device_id}; ignoring")
            else:
                logger.error(f"[BGP MONITOR] Request error checking BGP status for device {device_id}: {e}")
            return None
        except Exception as e:
            logger.error(f"[BGP MONITOR] Error checking BGP status for device {device_id}: {e}")
            return None
    
    def _update_device_bgp_status(self, device_id: str, bgp_status: Dict[str, Any]):
        """Update BGP status in the database.

        v0.5.264 (audit BGP-F2): per-device write lock serialises
        the 4-write sequence so a concurrent writer (on-demand
        refresh, manual-override toggle) can't interleave.
        """
        _lock = _bgp_write_lock_for(device_id)
        _lock.acquire()
        try:
            # Check if there's a manual override in place
            device_data = self.device_db.get_device(device_id)
            if device_data:
                manual_override = device_data.get('bgp_manual_override', False)
                manual_override_time = device_data.get('bgp_manual_override_time')
                
                if manual_override and manual_override_time:
                    # Check if manual override is recent (within last 2 minutes)
                    from datetime import datetime, timezone
                    try:
                        override_time = datetime.fromisoformat(manual_override_time.replace('Z', '+00:00'))
                        current_time = datetime.now(timezone.utc)
                        time_diff = (current_time - override_time).total_seconds()
                        
                        if time_diff < 120:  # 2 minutes
                            logger.info(f"[BGP MONITOR] Skipping update for device {device_id} - manual override active ({time_diff:.1f}s ago)")
                            return
                        else:
                            logger.info(f"[BGP MONITOR] Manual override expired for device {device_id} ({time_diff:.1f}s ago), proceeding with update")
                    except Exception as e:
                        logger.warning(f"[BGP MONITOR] Error parsing manual override time: {e}")
            
            # Update device statistics
            self.device_db.update_device_statistics(device_id, {
                'bgp_established': bgp_status['bgp_established'],
                'bgp_ipv4_established': bgp_status['bgp_ipv4_established'],
                'bgp_ipv6_established': bgp_status['bgp_ipv6_established'],
                'bgp_ipv4_state': bgp_status['bgp_ipv4_state'],
                'bgp_ipv6_state': bgp_status['bgp_ipv6_state'],
                'bgp_state': bgp_status['bgp_state'],
                'bgp_neighbors': bgp_status['bgp_neighbors'],
                'last_bgp_check': bgp_status['last_check']
            })
            
            # Update main devices table with BGP status.
            # v0.5.193: an earlier comment claimed `bgp_established`
            # and `last_bgp_check` were missing columns; they exist
            # (devices schema lines ~296+301 of utils/device_database
            # .py). Skipping them left the top-level rollup pinned at
            # `bgp_established=0` forever — so any UI reading the
            # devices table saw BGP-down even when IPv4 was
            # Established, driving the BGP chip yellow.
            update_data = {
                'bgp_established': bgp_status['bgp_established'],
                'bgp_ipv4_established': bgp_status['bgp_ipv4_established'],
                'bgp_ipv6_established': bgp_status['bgp_ipv6_established'],
                'bgp_ipv4_state': bgp_status['bgp_ipv4_state'],
                'bgp_ipv6_state': bgp_status['bgp_ipv6_state'],
                'bgp_neighbors': bgp_status['bgp_neighbors'],
                'last_bgp_check': bgp_status['last_check'],
            }
            
            # Clear manual override flag when monitor takes over
            if device_data and device_data.get('bgp_manual_override', False):
                update_data['bgp_manual_override'] = False
                update_data['bgp_manual_override_time'] = None
                logger.info(f"[BGP MONITOR] Cleared manual override flag for device {device_id}")
            
            self.device_db.update_device(device_id, update_data)
            
            # Log BGP status event.
            # v0.5.264 (audit BGP-F3): dedup against the last-logged
            # bgp_state per device — steady-state Established polls
            # at 10s x 100 devices produced ~864k rows/day pre-fix.
            _cur_state = bgp_status.get('bgp_state') or "Unknown"
            with _LAST_BGP_STATE_LOGGED_LOCK:
                _prev_state = _LAST_BGP_STATE_LOGGED.get(device_id)
                _should_log = _prev_state != _cur_state
                if _should_log:
                    _LAST_BGP_STATE_LOGGED[device_id] = _cur_state
            if _should_log:
                self.device_db.log_device_event(device_id, "bgp_status_check", {
                    'bgp_established': bgp_status['bgp_established'],
                    'bgp_ipv4_established': bgp_status['bgp_ipv4_established'],
                    'bgp_ipv6_established': bgp_status['bgp_ipv6_established'],
                    'bgp_ipv4_state': bgp_status['bgp_ipv4_state'],
                    'bgp_ipv6_state': bgp_status['bgp_ipv6_state'],
                    'total_neighbors': bgp_status['total_neighbors'],
                    'neighbors': bgp_status['bgp_neighbors'],
                    'transition_from': _prev_state,
                })

            # Per-protocol state-history timeline (de-dupes against last row,
            # so steady-state Established polls don't bloat the table).
            try:
                self.device_db.add_state_transition(
                    device_id,
                    "bgp",
                    bgp_status.get("bgp_state") or "Unknown",
                    detail={
                        "ipv4": bgp_status.get("bgp_ipv4_state"),
                        "ipv6": bgp_status.get("bgp_ipv6_state"),
                        "neighbors": bgp_status.get("total_neighbors"),
                    },
                )
            except Exception as _e:
                logger.debug(f"[BGP MONITOR] state-history insert skipped: {_e}")

            logger.info(f"[BGP MONITOR] ✅ Updated BGP status for device {device_id}: established={bgp_status['bgp_established']}, ipv4={bgp_status['bgp_ipv4_established']}, ipv6={bgp_status['bgp_ipv6_established']}, ipv4_state={bgp_status['bgp_ipv4_state']}, ipv6_state={bgp_status['bgp_ipv6_state']}")
            
        except Exception as e:
            logger.error(f"[BGP MONITOR] Error updating BGP status for device {device_id}: {e}")
        finally:
            _lock.release()

    def force_check_all(self):
        """Force an immediate BGP status check for all devices."""
        if not self.is_running:
            logger.warning("[BGP MONITOR] Monitor is not running, cannot force check")
            return
        
        devices = self._get_bgp_devices()
        if devices:
            logger.info(f"[BGP MONITOR] Force checking BGP status for {len(devices)} devices")
            self._check_bgp_status_batch(devices)
        else:
            logger.info("[BGP MONITOR] No BGP devices found for force check")
    
    def get_monitor_status(self) -> Dict[str, Any]:
        """Get current monitor status."""
        return {
            'is_running': self.is_running,
            'check_interval': self.check_interval,
            'max_workers': self.max_workers,
            'server_url': self.server_url,
            'thread_alive': self.monitor_thread.is_alive() if self.monitor_thread else False
        }


class BGPStatusManager:
    """Manager class for BGP status monitoring"""

    def __init__(self, device_db, server_url: str = None):
        if not server_url:
            server_url = _default_self_url()
        """
        Initialize BGP status manager.
        
        Args:
            device_db: DeviceDatabase instance
            server_url: OSTG server URL
        """
        self.device_db = device_db
        self.server_url = server_url
        self.monitor = None
        self._initialize_monitor()
    
    def _initialize_monitor(self):
        """Initialize the BGP status monitor."""
        try:
            self.monitor = BGPStatusMonitor(
                device_db=self.device_db,
                server_url=self.server_url,
                check_interval=10,  # Check every 10 seconds
                max_workers=5       # Use 5 worker threads
            )
            logger.info("[BGP MANAGER] BGP status monitor initialized")
        except Exception as e:
            logger.error(f"[BGP MANAGER] Failed to initialize BGP status monitor: {e}")
    
    # v0.5.249 (audit U monitor-running-flag): expose the inner
    # BGPStatusMonitor's is_running so `/api/monitors/health`'s
    # `getattr(bgp_monitor, "is_running", False)` returns the
    # real state instead of the default False. Pre-fix, the
    # Manager wrapper had no is_running attribute of its own, so
    # the health endpoint reported BGP as DOWN even while ticks
    # were happening (operator on srv06 2026-09-02 saw BGP ✗ DOWN
    # in the monitor-details dialog with heartbeats 5s fresh).
    # Same pattern ISISMonitor added in an earlier version.
    @property
    def is_running(self) -> bool:
        return bool(self.monitor and getattr(self.monitor, "is_running", False))

    def start_monitoring(self):
        """Start BGP status monitoring."""
        if self.monitor:
            self.monitor.start()
        else:
            logger.error("[BGP MANAGER] Monitor not initialized")
    
    def stop_monitoring(self):
        """Stop BGP status monitoring."""
        if self.monitor:
            self.monitor.stop()
        else:
            logger.error("[BGP MANAGER] Monitor not initialized")
    
    def force_check(self):
        """Force an immediate BGP status check."""
        if self.monitor:
            self.monitor.force_check_all()
        else:
            logger.error("[BGP MANAGER] Monitor not initialized")
    
    def get_status(self) -> Dict[str, Any]:
        """Get monitor status."""
        if self.monitor:
            return self.monitor.get_monitor_status()
        else:
            return {'error': 'Monitor not initialized'}
    
    def update_check_interval(self, interval: int):
        """Update the check interval."""
        if self.monitor:
            self.monitor.check_interval = interval
            logger.info(f"[BGP MANAGER] Updated check interval to {interval} seconds")
        else:
            logger.error("[BGP MANAGER] Monitor not initialized")
