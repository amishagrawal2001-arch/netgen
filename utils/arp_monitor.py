"""
ARP Status Monitoring System for OSTG
Multi-threaded ARP status monitoring with database updates
"""

import threading
import time
import logging
import subprocess
import requests
from collections import defaultdict
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any
from concurrent.futures import ThreadPoolExecutor, as_completed
import queue

from utils import own_calls
from utils.vlan_names import vlan_interface

# Configure logging
logger = logging.getLogger(__name__)

# v0.5.262 (audit ARP-4 + ARP-7): serialize DB writes per device_id
# so the 4-write update sequence in `_update_device_arp_status`
# can't interleave with a concurrent on-demand refresh writer for
# the same device. Prior to the lock two writers could produce
# torn state where `devices.arp_ipv4_resolved` disagreed with
# `device_statistics.arp_ipv4_resolved`.
_ARP_WRITE_LOCKS: Dict[str, threading.Lock] = defaultdict(threading.Lock)
_ARP_WRITE_LOCKS_META_LOCK = threading.Lock()


def _arp_write_lock_for(device_id: str) -> threading.Lock:
    """Return the process-wide lock for a given device_id. The
    per-key `defaultdict` is not thread-safe against concurrent
    key creation, so we guard the "create-or-return" step with a
    tiny meta-lock. The actual lock is held OUTSIDE the meta-lock,
    so contention is per-device."""
    with _ARP_WRITE_LOCKS_META_LOCK:
        return _ARP_WRITE_LOCKS[device_id]


# v0.5.262 (audit ARP-10): dedup `log_device_event` against the
# last logged arp_status per device_id. Pre-fix every 30s poll
# wrote one row per device — 288k rows/day at 100 devices; the
# `device_events` table dominated DB size within weeks. The
# state-history table already dedup's via `add_state_transition`;
# do the same here so events are emitted only on transition.
_LAST_ARP_STATUS_LOGGED: Dict[str, str] = {}
_LAST_ARP_STATUS_LOGGED_LOCK = threading.Lock()


# v0.5.381 (audit monitor U1): purge per-device caches when a
# device is removed from the DB. Pre-fix, every monitor kept a
# `_LAST_*_STATE_LOGGED` dict + a per-device write-lock dict that
# NEVER pruned entries — even for devices that no longer exist.
# Over months of add/delete churn these dicts grew unbounded
# (small per entry, but real). `device_database.remove_device`
# now calls `on_device_deleted(device_id)` on each monitor's
# module to drop these entries. Best-effort: exceptions swallowed
# so a monitor import failure doesn't block the delete path.
def on_device_deleted(device_id: str) -> None:
    """Drop per-device caches. Called by remove_device after
    the DELETE commits."""
    try:
        with _LAST_ARP_STATUS_LOGGED_LOCK:
            _LAST_ARP_STATUS_LOGGED.pop(device_id, None)
    except Exception:
        pass
    # v0.5.262 introduced per-device ARP write locks — sibling
    # dict is `_ARP_WRITE_LOCKS`. Purge that too.
    try:
        with _ARP_WRITE_LOCKS_META_LOCK:
            _ARP_WRITE_LOCKS.pop(device_id, None)
    except Exception:
        pass

def _default_self_url():
    """Default self-loopback URL the monitors call back into.

    Reads NETGEN_SERVER_PORT (or legacy OSTG_SERVER_PORT) env var,
    falling back to 5050 — the actual port netgen-server binds to.
    The previous hardcoded `localhost:5051` was a stale carryover from
    an older port assignment and caused every monitor poll to log
    "[ARP/BGP/OSPF MONITOR] ... Connection refused" until run_tgen_server
    was patched to pass an explicit server_url. Belt-and-braces: also
    fix the default here so a caller that forgets the kwarg still
    gets the right port.
    """
    import os as _os
    port = (_os.environ.get("NETGEN_SERVER_PORT")
            or _os.environ.get("OSTG_SERVER_PORT")
            or "5050")
    try:
        port = int(port)
    except (TypeError, ValueError):
        port = 5050
    return f"http://localhost:{port}"


class ARPStatusMonitor:
    """Multi-threaded ARP status monitoring system"""

    def __init__(self, device_db, server_url: str = None,
                 check_interval: int = 30, max_workers: int = 5):
        if not server_url:
            server_url = _default_self_url()
        """
        Initialize ARP status monitor.
        
        Args:
            device_db: DeviceDatabase instance
            server_url: OSTG server URL
            check_interval: Interval between ARP status checks (seconds)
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
        
        logger.info(f"[ARP MONITOR] Initialized with interval={check_interval}s, workers={max_workers}")
    
    def start(self):
        """Start the ARP status monitoring thread."""
        if self.is_running:
            logger.warning("[ARP MONITOR] Monitor is already running")
            return

        # v0.5.281 (ARP-GUARD-1): startup self-check. Report the
        # ARP-plane invariants that the gateway-orange saga (v0.5.254
        # → v0.5.280) taught us to watch. Anything reported as WRONG
        # here is a signal that the endpoint will produce a false-
        # orange (or false-green) result on the next poll.
        try:
            self._log_arp_plane_self_check()
        except Exception as _exc:
            logger.warning(f"[ARP MONITOR] self-check raised: {_exc}")

        # v0.5.282 (ARP-J3): sweep sysctls that block secondary-IP
        # ARP replies. v0.5.280 (DHCP-K1) sets these per-anchor
        # inside `_ensure_ipv4_address` — but that path only runs on
        # DHCP-server (re)start. If an operator upgrades to v0.5.280
        # or v0.5.282 without restarting the DHCP-server device, the
        # sysctl fix never fires and switches still can't ping the
        # anchor. Sweep at monitor start so EXISTING deployments
        # benefit immediately: set `net.ipv4.conf.all.arp_ignore=0`
        # and `net.ipv4.conf.all.arp_announce=0` — those propagate
        # to per-interface via the kernel's OR-with-`all` semantics.
        # Best-effort; log at debug when sysctl isn't available
        # (rootless container, sysctl locked). Non-fatal.
        try:
            self._sweep_arp_sysctls()
        except Exception as _exc:
            logger.warning(f"[ARP MONITOR] sysctl sweep raised: {_exc}")

        # v0.5.284 (ARP-J5): replay `_ensure_ipv4_address` for every
        # existing Running DHCP-server device. The whole cluster of
        # anchor-side fixes — v0.5.275 (DHCP-J2 VRF connected-route
        # install), v0.5.280 (DHCP-K1 per-anchor sysctl + K2 anchor
        # registration for periodic re-arp), v0.5.282 (ARP-J1 VRF
        # local-table install) — lives inside `_ensure_ipv4_address`.
        # That helper only runs when a DHCP-server device is
        # (re)started. If the operator upgrades netgen-server but
        # never touches the DHCP device from the UI, NONE of those
        # fixes run on their existing anchors. Replay at monitor
        # start so an operator gets every fix on next
        # `systemctl restart netgen-server` without needing to also
        # remove-and-re-add the DHCP device.
        try:
            self._replay_dhcp_anchor_setup()
        except Exception as _exc:
            logger.warning(f"[ARP MONITOR] DHCP anchor replay raised: {_exc}")

        # v0.5.287 (audit anchor-gateway-collision, fix C): scan
        # parent NICs of active DHCP-server subifs for orphaned
        # anchor IPs. If an anchor drifted onto the parent (from a
        # prior no-VLAN device or the pre-v0.5.287 server_ip==
        # gateway bug), the kernel installs a connected route for
        # its /24 in the default VRF via the parent — and ARP
        # replies for sibling anchors on the vlan subif get routed
        # out UNTAGGED into the switch's trunk (which drops them
        # as untagged garbage). WARN only, never auto-delete:
        # deleting IPs is destructive and an operator may have
        # placed one intentionally. Stop→start on the DHCP device
        # will trigger fix B cleanup and remove the orphan.
        try:
            self._scan_parent_nic_drift()
        except Exception as _exc:
            logger.warning(
                f"[ARP MONITOR] parent-NIC drift scan raised: {_exc}"
            )

        # v0.5.354 (audit dhcpv6-scanner-parity): v6 mirror. A pre-
        # v0.5.335 v6 anchor that landed on the parent NIC produces
        # the same symptom class the v4 scanner catches (NDP replies
        # routed via the parent's default-VRF connected route land
        # UNTAGGED on the switch trunk). WARN-only, same as the v4
        # sibling — deleting v6 addresses is destructive; stop→start
        # triggers v0.5.352 D6 parent-NIC sweep.
        try:
            self._scan_parent_nic_drift_v6()
        except Exception as _exc:
            logger.warning(
                f"[ARP MONITOR] v6 parent-NIC drift scan raised: {_exc}"
            )

        # v0.5.290 (audit anchor-DAD, part 3): scan the local
        # routing table for stale `local <ip> dev <iface>` entries
        # whose <ip> is no longer on <iface>. v0.5.286 (ARP-J6)
        # installs these explicitly; a subsequent `ip addr del`
        # (manual op, or the pre-v0.5.290 _remove_ipv4_address)
        # removed the address but the kernel didn'''t GC the
        # explicit local route. Kernel then treats the ghost IP
        # as netgen'''s own → drops incoming packets claiming
        # that source as martian → DHCP replies never see the
        # relayed request. WARN only, never auto-delete: an
        # operator may have installed a local route intentionally
        # (rare, but possible).
        try:
            self._scan_local_table_drift()
        except Exception as _exc:
            logger.warning(
                f"[ARP MONITOR] local-table drift scan raised: {_exc}"
            )

        # v0.5.354 (audit dhcpv6-scanner-parity): v6 mirror. v0.5.352
        # D1/D2 installs `local <ip>/128 dev <iface> table local` on
        # every v6 anchor; a manual `ip -6 addr del` (or a pre-v0.5.352
        # `_remove_ipv6_address`) leaves the local `/128` orphan and
        # the kernel martian-drops packets from that address on ANY
        # iface. AUTO-DELETE matches v0.5.293's v4 auto-cleanup — an
        # application-installed v6 local host route whose IP isn't on
        # the interface is by definition broken state.
        try:
            self._scan_local_table_drift_v6()
        except Exception as _exc:
            logger.warning(
                f"[ARP MONITOR] v6 local-table drift scan raised: {_exc}"
            )

        self.is_running = True
        self.stop_event.clear()
        self.monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self.monitor_thread.start()
        logger.info("[ARP MONITOR] Started ARP status monitoring")

    def _log_arp_plane_self_check(self) -> None:
        """v0.5.281 (ARP-GUARD-1): dump the four invariants the
        gateway-orange class taught us to enforce. On any
        failure, log a WARNING that names the specific ship
        the regression would look like — so a future operator
        searching the log for `arp_ignore` or `anchor-arp`
        finds this before opening yet another ticket."""
        import subprocess as _subprocess
        # Invariant 1: arp_ignore should be 0 on the "all" scope so
        # secondary-IP replies work. v0.5.280 (DHCP-K1) set this on
        # anchor interfaces explicitly; the "all" default backs it up.
        try:
            _res = _subprocess.run(
                ["sysctl", "-n", "net.ipv4.conf.all.arp_ignore"],
                capture_output=True, text=True, timeout=3,
            )
            _val = (_res.stdout or "").strip()
            if _val and _val != "0":
                logger.warning(
                    f"[ARP MONITOR] SELF-CHECK: "
                    f"net.ipv4.conf.all.arp_ignore={_val} "
                    f"(expected 0). Secondary-IP ARP replies may be "
                    f"dropped — the v0.5.280 class of 'switch can't "
                    f"ping netgen anchor' regression."
                )
        except Exception:
            pass
        # Invariant 2: the anchor re-arp thread is alive when any
        # anchors are registered. Without this the switch's MAC
        # table ages out and the anchor becomes unreachable.
        try:
            from utils import dhcp as _dhcp
            _anchors = list(_dhcp._ANCHOR_ARP_REFRESH.values())
            _thread_alive = (
                _dhcp._ANCHOR_ARP_THREAD is not None
                and _dhcp._ANCHOR_ARP_THREAD.is_alive()
            )
            if _anchors and not _thread_alive:
                logger.warning(
                    f"[ARP MONITOR] SELF-CHECK: "
                    f"{len(_anchors)} DHCP anchors registered but "
                    f"the re-arp refresh thread is not alive — v0.5.280 "
                    f"(DHCP-K2) regression. Switch MAC tables will age "
                    f"out. Restart the DHCP-server device to re-register."
                )
            elif _anchors:
                logger.info(
                    f"[ARP MONITOR] SELF-CHECK: {len(_anchors)} "
                    f"DHCP anchor(s) tracked by re-arp thread."
                )
        except Exception:
            pass
        # Invariant 3: the frr_manager lazy proxy is imported so
        # VRF detection doesn't cold-init Docker on the hot path.
        # v0.5.277 (ARP-H2) — the 2s-Docker-connect race that
        # produced silent-orange.
        try:
            from utils.frr_docker import frr_manager as _fm  # noqa: F401
        except Exception as _fm_exc:
            logger.warning(
                f"[ARP MONITOR] SELF-CHECK: cannot import "
                f"frr_manager lazy proxy ({_fm_exc}); ARP-status "
                f"endpoint will fall back to default netns for "
                f"VRF-scoped devices — v0.5.277 (ARP-H2) regression."
            )
    
    def stop(self):
        """Stop the ARP status monitoring thread."""
        if not self.is_running:
            logger.warning("[ARP MONITOR] Monitor is not running")
            return
        
        self.is_running = False
        self.stop_event.set()
        
        if self.monitor_thread and self.monitor_thread.is_alive():
            self.monitor_thread.join(timeout=5)
            if self.monitor_thread.is_alive():
                logger.warning("[ARP MONITOR] Monitor thread did not stop gracefully")
        
        logger.info("[ARP MONITOR] Stopped ARP status monitoring")

    def _sweep_arp_sysctls(self) -> None:
        """v0.5.282 (ARP-J3): set the sysctls that block secondary-
        IP ARP replies. Applied at ARP-monitor start so existing
        deployments benefit without needing to restart any DHCP
        device (the DHCP anchor add path already sets these per-
        interface via v0.5.280 DHCP-K1, but that only runs on
        (re)start).

        The Linux kernel semantics for `net.ipv4.conf.<iface>.<key>`
        is `max(all, <iface>)` for arp_ignore and `max(all, <iface>)`
        for arp_announce — so setting `all=0` doesn't force per-
        interface to 0 if the per-interface value is >0. Set BOTH
        `all` and `default` (default = template for new interfaces)
        to establish a safe baseline. The v0.5.280 per-anchor
        override still runs and force-sets specific interfaces to 0.
        """
        import subprocess as _subprocess
        # First: baseline the `all` and `default` scopes.
        _pairs = [
            ("net.ipv4.conf.all.arp_ignore", "0"),
            ("net.ipv4.conf.all.arp_announce", "0"),
            ("net.ipv4.conf.default.arp_ignore", "0"),
            ("net.ipv4.conf.default.arp_announce", "0"),
        ]
        for _key, _val in _pairs:
            try:
                _res = _subprocess.run(
                    ["sysctl", "-w", f"{_key}={_val}"],
                    capture_output=True, text=True, timeout=3,
                )
                if _res.returncode == 0:
                    logger.info(f"[ARP MONITOR] sysctl {_key}={_val}")
                else:
                    logger.debug(
                        f"[ARP MONITOR] sysctl {_key}={_val} "
                        f"returned {_res.returncode}: {_res.stderr.strip()}"
                    )
            except Exception as _exc:
                logger.debug(
                    f"[ARP MONITOR] sysctl {_key}={_val} skipped: {_exc}"
                )

        # v0.5.283 (ARP-J4): the `all` baseline above is INSUFFICIENT
        # for existing interfaces. The kernel computes the effective
        # arp_ignore for an interface as `max(all, <iface>)` — so
        # setting `all=0` while a per-interface value is >0 leaves
        # the effective value at >0 (still blocking secondary-IP
        # replies). My v0.5.282 comment even called this out but I
        # only set `all` + `default`, and `default` doesn't touch
        # existing interfaces (it's the template for new ones).
        # This ship iterates every existing interface and force-
        # sets per-interface arp_ignore/arp_announce to 0. That's
        # what actually makes the effective value 0.
        try:
            _link = _subprocess.run(
                ["ip", "-o", "link", "show"],
                capture_output=True, text=True, timeout=5,
            )
            if _link.returncode != 0:
                logger.debug(
                    f"[ARP MONITOR] `ip link show` returned "
                    f"{_link.returncode}; per-interface sysctl "
                    f"sweep skipped"
                )
                return
            _ifaces: list = []
            for _line in (_link.stdout or "").splitlines():
                # Line shape: "<idx>: <name>: <BROADCAST,...>"
                if ":" not in _line:
                    continue
                _parts = _line.split(":", 2)
                if len(_parts) < 2:
                    continue
                _name = _parts[1].strip().split("@", 1)[0]
                if not _name or _name == "lo":
                    continue
                _ifaces.append(_name)
            _changed = 0
            for _iface in _ifaces:
                for _key in ("arp_ignore", "arp_announce"):
                    _sysctl_key = f"net.ipv4.conf.{_iface}.{_key}"
                    try:
                        _cur = _subprocess.run(
                            ["sysctl", "-n", _sysctl_key],
                            capture_output=True, text=True, timeout=2,
                        )
                        _cur_val = (_cur.stdout or "").strip()
                        if _cur_val == "0":
                            continue
                        _set = _subprocess.run(
                            ["sysctl", "-w", f"{_sysctl_key}=0"],
                            capture_output=True, text=True, timeout=2,
                        )
                        if _set.returncode == 0:
                            logger.info(
                                f"[ARP MONITOR] sysctl {_sysctl_key} "
                                f"{_cur_val}→0"
                            )
                            _changed += 1
                    except Exception:
                        pass
            logger.info(
                f"[ARP MONITOR] per-interface sysctl sweep: "
                f"{len(_ifaces)} iface(s), {_changed} value(s) "
                f"changed"
            )
        except Exception as _exc:
            logger.debug(
                f"[ARP MONITOR] per-interface sysctl sweep failed: "
                f"{_exc}"
            )

    def _replay_dhcp_anchor_setup(self) -> None:
        """v0.5.284 (ARP-J5): iterate every Running DHCP-server
        device and re-invoke `_ensure_ipv4_address` for its anchor
        so the whole cluster of v0.5.275/280/282 fixes fires on
        existing deployments without needing to restart the DHCP
        device.

        Idempotent by design — `_ensure_ipv4_address` checks
        whether the IP is already on the interface and short-
        circuits the address-add ("File exists"), but the
        post-add plumbing (VRF connected-route probe, VRF local-
        table probe, per-anchor sysctl, gratuitous ARP, anchor
        registration for periodic re-arp) all runs on both the
        fresh-add AND already-assigned paths. So this replay
        does the RIGHT thing for a pre-existing anchor: leaves
        the address alone, but forces every guard to fire.

        Best-effort. Failures logged at warning (rooted commands
        may fail in rootless dev environments) but do NOT prevent
        the monitor from starting.
        """
        try:
            devices = self.device_db.get_all_devices()
        except Exception as _exc:
            logger.warning(
                f"[ARP MONITOR] anchor replay: get_all_devices "
                f"failed: {_exc}"
            )
            return
        _dhcp_servers = [
            d for d in (devices or [])
            if (d.get("status") == "Running"
                and str(d.get("dhcp_mode") or "").lower() == "server")
        ]
        if not _dhcp_servers:
            logger.info(
                "[ARP MONITOR] anchor replay: no Running DHCP-server "
                "devices; nothing to replay"
            )
            return
        try:
            from utils.dhcp import _ensure_ipv4_address, _ensure_ipv6_address
        except Exception as _imp_exc:
            logger.warning(
                f"[ARP MONITOR] anchor replay: cannot import "
                f"_ensure_ipv4_address / _ensure_ipv6_address: {_imp_exc}"
            )
            return
        # Normalize the display-form iface (`vlanN@ensXfY`) → `vlanN`
        # the same way `_normalize_iface_name` does. Avoid importing
        # utils.dhcp._normalize_iface_name here to keep the coupling
        # narrow; the "@" split is stable and the only normalization
        # we need.
        def _norm(_iface: str) -> str:
            return (_iface or "").split("@", 1)[0]
        _replayed = 0
        _failed = 0
        for _dev in _dhcp_servers:
            _dev_id = _dev.get("device_id") or "?"
            _iface = (
                _dev.get("interface")
                or _dev.get("server_interface")
                or ""
            )
            _vlan = str(_dev.get("vlan") or "0").strip()
            # Prefer the vlan sub-interface when a VLAN is set
            # (mirrors v0.5.279 ARP-H6 in the ARP endpoint).
            if _vlan and _vlan != "0":
                _iface = vlan_interface(_vlan, _dev.get("interface"))
            _iface = _norm(_iface)
            if not _iface:
                logger.debug(
                    f"[ARP MONITOR] anchor replay: device {_dev_id} "
                    f"has no interface; skipping"
                )
                continue
            _dhcp_cfg = _dev.get("dhcp_config")
            if isinstance(_dhcp_cfg, str):
                try:
                    import json as _json
                    _dhcp_cfg = _json.loads(_dhcp_cfg)
                except Exception:
                    _dhcp_cfg = {}
            if not isinstance(_dhcp_cfg, dict):
                _dhcp_cfg = {}
            _pool_start = (
                _dhcp_cfg.get("pool_start")
                or _dev.get("dhcp_pool_start")
                or ""
            )
            _pool_end = (
                _dhcp_cfg.get("pool_end")
                or _dev.get("dhcp_pool_end")
                or ""
            )
            # v0.5.309 (audit dhcpv6-lease-e2e): only skip the WHOLE
            # device when BOTH v4 AND v6 pools are absent. Pre-fix,
            # a v6-only DHCPv6-server device (no v4 pool at all)
            # was skipped here before the v6 anchor replay below
            # could run — so on netgen-server restart the v6 anchor
            # silently disappeared and dnsmasq stopped answering
            # DHCPv6 SOLICITs. Peek at the v6 pool fields inline
            # so this guard doesn't short-circuit v6-only devices.
            _peek_v6_start = str(_dhcp_cfg.get("ipv6_pool_start") or "")
            _peek_v6_end = str(_dhcp_cfg.get("ipv6_pool_end") or "")
            _has_v4 = bool(_pool_start and _pool_end)
            _has_v6 = bool(_peek_v6_start and _peek_v6_end)
            if not (_has_v4 or _has_v6):
                logger.debug(
                    f"[ARP MONITOR] anchor replay: device {_dev_id} "
                    f"has no v4 or v6 pool range; skipping"
                )
                continue
            _gateway = (
                _dhcp_cfg.get("gateway")
                or _dev.get("dhcp_gateway")
                or ""
            )
            _mask = (
                _dhcp_cfg.get("mask")
                or _dev.get("ipv4_mask")
                or ""
            )
            # v0.5.295 (audit anchor-replay-relay-mode): the v0.5.245
            # relay-mode guard in _ensure_ipv4_address short-circuits
            # when relay_return_hop is set. But this replay path
            # never read the field from dhcp_config, so on every
            # netgen-server restart the anchor got re-installed on
            # relay-mode DHCP-server devices. Symptom on srv06
            # 2026-09-11: operator hit the anchor-collision +
            # self-loop drop again after every restart, despite
            # v0.5.245 having been in place since three sessions ago.
            # Propagate the field.
            _relay_return_hop = str(
                _dhcp_cfg.get("relay_return_hop") or ""
            )
            # v0.5.309 (audit dhcpv6-lease-e2e): only replay v4 anchor
            # when a v4 pool is defined AND v4 is enabled. Pre-fix,
            # the check `if not (_pool_start and _pool_end)` at :483
            # skipped devices with NO v4 pool — good — but for a
            # v6-only DHCPv6-server device, `pool_start`/`pool_end`
            # are also empty, so the whole device was skipped and
            # the v6 anchor never got replayed. Split into two
            # separate replays: v4 pool if present, v6 pool if
            # present, and only skip the WHOLE device when neither
            # is defined.
            _v4_enabled_dc = bool(_dhcp_cfg.get("ipv4_enabled", True))
            if _pool_start and _pool_end and _v4_enabled_dc:
                try:
                    _ensure_ipv4_address(
                        _iface, str(_pool_start), str(_pool_end),
                        gateway=str(_gateway or ""),
                        ipv4_mask=str(_mask or ""),
                        container=None,
                        relay_return_hop=_relay_return_hop,
                    )
                    _replayed += 1
                    logger.info(
                        f"[ARP MONITOR] anchor replay: device {_dev_id} "
                        f"iface={_iface} v4 pool={_pool_start}-{_pool_end} "
                        f"replayed"
                    )
                except Exception as _rep_exc:
                    _failed += 1
                    logger.warning(
                        f"[ARP MONITOR] anchor replay: device {_dev_id} "
                        f"iface={_iface} v4 failed: {_rep_exc}"
                    )

            # v0.5.309: mirror v4 replay for the v6 pool anchor. The
            # server's IPv6 (e.g. 2001:db8:30::1/64) sits on the vlan
            # sub-if for dnsmasq to bind. If the interface got
            # flushed (netgen-server restart, arp_monitor sweep,
            # container recreate), the anchor disappears and dnsmasq
            # stops answering DHCPv6 SOLICITs. Symptom: client sees
            # SLAAC-derived address (from RA still emitted by
            # dnsmasq) but never gets a DHCPv6 lease. Same shape as
            # v4 anchor drift the v0.5.295 v4 replay fixed.
            _v6_enabled_dc = bool(_dhcp_cfg.get("ipv6_enabled", False))
            _v6_pool_start = str(_dhcp_cfg.get("ipv6_pool_start") or "")
            _v6_pool_end = str(_dhcp_cfg.get("ipv6_pool_end") or "")
            _v6_prefix = str(_dhcp_cfg.get("ipv6_prefix") or "64")
            _v6_server_ip = str(
                _dhcp_cfg.get("ipv6_server_ip")
                or _dhcp_cfg.get("ipv6_server")
                or ""
            )
            if _v6_enabled_dc and _v6_pool_start and _v6_pool_end:
                # v0.5.336 (audit dhcpv6-monitor-replay-l3-remote):
                # mirror the v0.5.335 relay-mode carve-out from
                # start_dhcp_server. Pre-fix, this replay path
                # unconditionally re-added a pool-subnet IP to the
                # server's iface on every tick, which SILENTLY UNDOES
                # v0.5.335 — the fix in start_dhcp_server swept the
                # stale anchor on Apply, but then the next arp_monitor
                # tick re-added it. Any relay-mode DHCPv6 server (like
                # srv06 device5 serving 2001:db8:30::/64 from vlan20
                # 2001:db8:20::2) would regress within a minute of
                # applying v0.5.335.
                #
                # Detect L3-remote by comparing the pool's IPv6
                # network with the iface's own IPv6 subnets (link-
                # local excluded). Same shape used by start_dhcp_server.
                # v0.5.339 (audit dhcpv6-l3remote-authoritative-source):
                # use the DEVICE's declared ipv6_address as the source
                # of truth, NOT the iface's runtime v6 subnets. See
                # start_dhcp_server's twin comment. Rationale: the
                # stale pool-subnet anchor from a pre-v0.5.335 apply
                # LIVES on the iface, so the runtime check flips to
                # "direct-attached" and this replay re-adds the
                # anchor forever. Operator on srv06 2026-09-15: after
                # v0.5.338 upgrade, arp_monitor kept re-anchoring
                # `2001:db8:30::1/64` on vlan20 (device5 device
                # subnet is `2001:db8:20::/64`, pool subnet is
                # `2001:db8:30::/64` — L3-remote per operator intent,
                # runtime says direct-attached because of the stale
                # anchor).
                #
                # Fall back to the v0.5.336 runtime-iface check only
                # when the device row has no ipv6_address (test
                # harness, dry-run).
                import ipaddress as _ipa6
                _pool_is_l3_remote_v6 = False
                try:
                    _pool_net6 = _ipa6.IPv6Network(
                        f"{_v6_pool_start}/{_v6_prefix}", strict=False,
                    )
                    _dev_ipv6_raw = str(
                        _dev.get("ipv6_address") or ""
                    ).strip()
                    _dev_v6_addr = ""
                    _dev_v6_pfx = ""
                    if _dev_ipv6_raw:
                        if "/" in _dev_ipv6_raw:
                            _dev_v6_addr, _dev_v6_pfx = _dev_ipv6_raw.split("/", 1)
                        else:
                            _dev_v6_addr = _dev_ipv6_raw
                            _dev_v6_pfx = "64"
                    if _dev_v6_addr and _dev_v6_pfx:
                        try:
                            _dev_net = _ipa6.IPv6Network(
                                f"{_dev_v6_addr}/{_dev_v6_pfx}",
                                strict=False,
                            )
                            _pool_is_l3_remote_v6 = not _pool_net6.overlaps(
                                _dev_net
                            )
                            logger.debug(
                                f"[ARP MONITOR] v0.5.339 L3-remote "
                                f"check for device {_dev_id}: pool "
                                f"{_v6_pool_start}/{_v6_prefix} vs "
                                f"device subnet {_dev_net} → "
                                f"l3_remote={_pool_is_l3_remote_v6} "
                                f"(source: device_db.ipv6_address)"
                            )
                        except (_ipa6.AddressValueError, ValueError):
                            _dev_v6_addr = ""  # fall back to runtime
                    if not _dev_v6_addr:
                        # Fallback: v0.5.336 runtime-iface check.
                        _iface_v6_nets = []
                        try:
                            from utils.dhcp import _parse_ipv6 as _pv6
                            for _entry in (_pv6(_iface, container=None) or []):
                                _e_ip = _entry.get("ip") or ""
                                _e_pfx = _entry.get("prefix")
                                if not _e_ip or _e_pfx in (None, ""):
                                    continue
                                try:
                                    if _ipa6.IPv6Address(_e_ip).is_link_local:
                                        continue
                                    _iface_v6_nets.append(
                                        _ipa6.IPv6Network(
                                            f"{_e_ip}/{_e_pfx}",
                                            strict=False,
                                        )
                                    )
                                except (_ipa6.AddressValueError, ValueError):
                                    continue
                        except Exception as _iface_probe_exc:
                            logger.debug(
                                f"[ARP MONITOR] v0.5.336 iface v6 probe "
                                f"failed for {_iface}: {_iface_probe_exc} "
                                f"(non-fatal; falling through to anchor)"
                            )
                        if _iface_v6_nets:
                            _pool_is_l3_remote_v6 = not any(
                                _pool_net6.overlaps(_n) for _n in _iface_v6_nets
                            )
                except (_ipa6.AddressValueError, ValueError) as _remote_exc:
                    logger.debug(
                        f"[ARP MONITOR] v0.5.336 pool-remote check "
                        f"failed for {_v6_pool_start}/{_v6_prefix}: "
                        f"{_remote_exc} (non-fatal)"
                    )

                if _pool_is_l3_remote_v6:
                    logger.debug(
                        f"[ARP MONITOR] v0.5.336 anchor replay skip: "
                        f"device {_dev_id} iface={_iface} v6 pool "
                        f"{_v6_pool_start}/{_v6_prefix} is L3-REMOTE "
                        f"(relay mode) — no anchor to replay"
                    )
                    # v0.5.339 (audit dhcpv6-l3remote-authoritative-source):
                    # tick-time sweep of stale pool-subnet anchors. Prior
                    # to v0.5.339, an operator who upgraded and left the
                    # stale anchor in place would need to explicitly
                    # re-apply device5 for start_dhcp_server's sweep to
                    # fire. With this, arp_monitor's next tick heals the
                    # state autonomously as soon as the device_db-based
                    # L3-remote detection kicks in. Uses the same
                    # `_remove_ipv6_address` the start_dhcp_server sweep
                    # uses.
                    try:
                        from utils.dhcp import (
                            _parse_ipv6 as _pv6_clean,
                            _remove_ipv6_address as _rmv6,
                        )
                        for _stale in (_pv6_clean(_iface, container=None) or []):
                            _stale_ip = _stale.get("ip") or ""
                            _stale_pfx = _stale.get("prefix")
                            if not _stale_ip or _stale_pfx in (None, ""):
                                continue
                            try:
                                if _ipa6.IPv6Address(_stale_ip).is_link_local:
                                    continue
                                if _ipa6.IPv6Address(_stale_ip) in _pool_net6:
                                    _rmv6(
                                        _iface, _stale_ip, str(_stale_pfx),
                                        container=None,
                                    )
                                    logger.info(
                                        f"[ARP MONITOR] v0.5.339 swept "
                                        f"stale pool-subnet anchor "
                                        f"{_stale_ip}/{_stale_pfx} off "
                                        f"{_iface} (relay mode; anchor "
                                        f"is a pre-v0.5.335 leftover)"
                                    )
                            except (_ipa6.AddressValueError, ValueError):
                                continue
                    except Exception as _sweep_exc:
                        logger.debug(
                            f"[ARP MONITOR] v0.5.339 tick-time stale "
                            f"anchor sweep raised for {_iface}: "
                            f"{_sweep_exc} (non-fatal)"
                        )
                    continue

                # Derive the anchor address the same way start_dhcp_
                # server does: prefer the operator-set ipv6_server_ip;
                # else default to the first host of the /prefix
                # containing the pool.
                if not _v6_server_ip:
                    try:
                        import ipaddress as _ipa
                        _net = _ipa.IPv6Network(
                            f"{_v6_pool_start}/{_v6_prefix}", strict=False,
                        )
                        _v6_server_ip = str(_net.network_address + 1)
                    except Exception:
                        _v6_server_ip = _v6_pool_start
                try:
                    _ensure_ipv6_address(
                        _iface, _v6_server_ip, _v6_prefix,
                        container=None,
                    )
                    _replayed += 1
                    logger.info(
                        f"[ARP MONITOR] anchor replay: device {_dev_id} "
                        f"iface={_iface} v6 anchor={_v6_server_ip}/{_v6_prefix} "
                        f"pool={_v6_pool_start}-{_v6_pool_end} replayed"
                    )
                except Exception as _rep6_exc:
                    _failed += 1
                    logger.warning(
                        f"[ARP MONITOR] anchor replay: device {_dev_id} "
                        f"iface={_iface} v6 failed: {_rep6_exc}"
                    )
        logger.info(
            f"[ARP MONITOR] anchor replay: {_replayed} replayed, "
            f"{_failed} failed (of {len(_dhcp_servers)} DHCP-server "
            f"devices)"
        )

    def _scan_parent_nic_drift(self) -> None:
        """v0.5.287 (audit anchor-gateway-collision, fix C): scan
        parent physical NICs of active DHCP-server subifs for
        orphaned anchor IPs.

        The failure mode this catches: a pre-v0.5.287 device (or
        the deleted-but-never-cleaned parent-NIC anchor from Fix B
        pre-history) left an IP on the parent NIC. The kernel then
        installs a connected route for its /24 in the default VRF
        via that parent. When the switch pings a sibling anchor
        (say 172.16.30.2 on vlan10), netgen's kernel generates a
        correct ARP reply but consults the routing table for the
        outbound interface, hits the default-VRF connected route
        via the parent, and sends the reply UNTAGGED. Switch trunk
        drops it. Operator sees 100% packet loss with no netgen-
        side error. Took 16+ ships to diagnose on srv06 2026-09-07.

        This method WARNS ONLY. It does not delete — deleting IPs
        is destructive and the operator may have configured one
        intentionally (management, out-of-band, etc.). The
        operator's fix is stop→start on the affected DHCP device,
        which triggers Fix B's parent-NIC cleanup.

        For each active DHCP-server device: derive its expected
        anchor candidates via `_collect_ipv4_anchor_candidates`,
        derive the parent of its subif, list the parent's IPv4
        addresses, and warn on any IP that matches a candidate.
        Unrelated IPs on the parent (management, etc.) are not
        candidates and don't trigger the warning.
        """
        try:
            devices = self.device_db.get_all_devices()
        except Exception as _exc:
            logger.warning(
                f"[ARP MONITOR] drift scan: get_all_devices failed: "
                f"{_exc}"
            )
            return
        _dhcp_servers = [
            d for d in (devices or [])
            if (d.get("status") == "Running"
                and str(d.get("dhcp_mode") or "").lower() == "server")
        ]
        if not _dhcp_servers:
            logger.debug(
                "[ARP MONITOR] drift scan: no Running DHCP-server "
                "devices; nothing to scan"
            )
            return
        try:
            from utils.dhcp import (
                _collect_ipv4_anchor_candidates,
                _iface_ipv4_addresses,
                _iface_parent,
            )
        except Exception as _imp_exc:
            logger.warning(
                f"[ARP MONITOR] drift scan: cannot import DHCP helpers: "
                f"{_imp_exc}"
            )
            return
        _warned_ifaces: set = set()
        for _dev in _dhcp_servers:
            _dev_id = _dev.get("device_id") or "?"
            _iface = (
                _dev.get("interface")
                or _dev.get("server_interface")
                or ""
            )
            _vlan = str(_dev.get("vlan") or "0").strip()
            if _vlan and _vlan != "0":
                _iface = vlan_interface(_vlan, _dev.get("interface"))
            _iface = (_iface or "").split("@", 1)[0]
            if not _iface:
                continue
            _parent = _iface_parent(_iface, container=None)
            if not _parent:
                # Device is configured directly on a parent NIC —
                # nothing to compare against a sibling subif. Skip.
                continue
            if _parent in _warned_ifaces:
                # Already warned about this parent for another
                # device on the same NIC — don't double-warn.
                continue
            _dhcp_cfg = _dev.get("dhcp_config")
            if isinstance(_dhcp_cfg, str):
                try:
                    import json as _json
                    _dhcp_cfg = _json.loads(_dhcp_cfg)
                except Exception:
                    _dhcp_cfg = {}
            if not isinstance(_dhcp_cfg, dict):
                _dhcp_cfg = {}
            try:
                _candidates = _collect_ipv4_anchor_candidates(_dhcp_cfg)
            except Exception:
                _candidates = set()
            if not _candidates:
                continue
            try:
                _parent_ips = _iface_ipv4_addresses(_parent, container=None)
            except Exception:
                _parent_ips = []
            _candidate_ips = {ip for ip, _pfx in _candidates}
            _orphans = [
                (ip, pfx) for ip, pfx in _parent_ips
                if ip in _candidate_ips
            ]
            if _orphans:
                _orphan_str = ", ".join(f"{ip}/{pfx}" for ip, pfx in _orphans)
                logger.warning(
                    f"[ARP MONITOR] DRIFT: parent NIC {_parent} carries "
                    f"anchor IP(s) that belong on subif {_iface} "
                    f"(device {_dev_id}): {_orphan_str}. This routes "
                    f"ARP replies for sibling anchors UNTAGGED through "
                    f"the parent, and the switch trunk drops them. "
                    f"Fix: stop→start the DHCP-server device (triggers "
                    f"v0.5.287 fix B cleanup). Manual: "
                    f"'sudo ip addr del <ip>/<pfx> dev {_parent}'."
                )
                _warned_ifaces.add(_parent)


    def _scan_local_table_drift(self) -> None:
        """v0.5.290 (audit anchor-DAD, part 3): find stale
        ``local <ip> dev <iface>`` entries in the local routing
        table whose ``<ip>`` is no longer present on ``<iface>``.

        The failure this catches: v0.5.286 (ARP-J6) installs
        ``ip route add local <ip>/32 dev <iface> ...`` explicitly
        to guarantee the kernel treats the anchor IP as ours,
        even under some VRF-race scenarios where the auto-install
        missed. But when the address is later removed from the
        interface (via ``ip addr del``, whether operator manual
        or pre-v0.5.290 ``_remove_ipv4_address``), the kernel
        does NOT auto-remove application-installed local routes.
        The route persists as a ghost. Kernel still treats the
        ghost IP as netgen'''s own → drops incoming packets
        whose src IP matches the ghost as suspected spoofing
        (martian source) → dnsmasq never sees relayed DHCP
        requests from switches whose IP happens to match a
        previous netgen anchor.

        Operator on srv06 2026-09-11 hit this exact tail after
        v0.5.289 (bind-dynamic) landed: config was correct,
        socket was in the right VRF, packets reached vlan10 —
        but dnsmasq still saw ZERO transactions because
        ``local 192.16.30.1 dev vlan10`` remained after
        ``ip addr del 192.16.30.1/24 dev vlan10``.

        WARN-only (never auto-delete). The remediation the log
        line names: ``sudo ip route del local <ip> dev <iface>
        table local``. Restarting the DHCP-server device also
        triggers v0.5.290 fix in ``_remove_ipv4_address`` which
        cleans the route on the stop path.
        """
        try:
            _res = subprocess.run(
                ["ip", "route", "show", "table", "local"],
                capture_output=True, text=True, timeout=5,
            )
        except Exception as _exc:
            logger.debug(
                f"[ARP MONITOR] local-table drift scan: "
                f"ip route show failed: {_exc}"
            )
            return
        _out = (_res.stdout or "")
        # Parse lines of the form:
        #   local <ip> dev <iface> proto kernel scope host src <ip>
        # We care about `local <ip> dev <iface>`.
        _ghosts = []
        for _line in _out.splitlines():
            _tokens = _line.strip().split()
            if len(_tokens) < 4 or _tokens[0] != "local":
                continue
            try:
                _dev_idx = _tokens.index("dev")
            except ValueError:
                continue
            if _dev_idx + 1 >= len(_tokens):
                continue
            _ip = _tokens[1]
            _iface = _tokens[_dev_idx + 1]
            # v0.5.293 (audit auto-cleanup-ghost, safety guards):
            # Only handle SINGLE-HOST anchor entries (the shape
            # v0.5.286 installs). Skip:
            #   - loopback (`lo`) — kernel manages its own local
            #     routes, netgen never uses lo as an anchor iface;
            #     and lo has multi-host CIDR entries like
            #     `local 127.0.0.0/8 dev lo` that we would falsely
            #     match as ghosts (127.0.0.0/8 is the whole /8
            #     network, not a host address on lo).
            #   - CIDR-notation entries (any `/` in the IP field) —
            #     v0.5.286 always installs /32 host routes; a
            #     subnet-shaped `local` entry is by definition
            #     something else (kernel-installed loopback range,
            #     rare admin-installed subnet ARP-proxy) and MUST
            #     NOT be auto-deleted.
            if _iface == "lo":
                continue
            if "/" in _ip:
                continue
            # Check whether _ip is currently on _iface.
            try:
                _addr = subprocess.run(
                    ["ip", "-4", "-o", "addr", "show", "dev", _iface],
                    capture_output=True, text=True, timeout=3,
                )
                _addr_out = (_addr.stdout or "")
            except Exception:
                continue
            # `inet <ip>/<pfx>` — grep for the ip followed by /
            if f" {_ip}/" not in _addr_out:
                _ghosts.append((_ip, _iface))
        if not _ghosts:
            logger.debug(
                "[ARP MONITOR] local-table drift scan: no ghosts"
            )
            return
        for _ip, _iface in _ghosts:
            # v0.5.293 (audit auto-cleanup-ghost): AUTO-DELETE
            # (was WARN-only in v0.5.290). Operator on srv06
            # 2026-09-11 hit the ghost twice in one session after
            # manual `ip addr del` cycles left orphaned entries
            # that broke DHCP-relay until the entry was manually
            # removed. WARN-only was too cautious — an
            # application-installed local route whose IP isn't
            # on the interface is by definition broken kernel
            # state with zero legitimate use case. Auto-delete
            # + WARN so the operator sees what happened.
            _rm_ok = False
            _rm_err = ""
            _rm_rc = -1
            try:
                _rm = subprocess.run(
                    [
                        "ip", "route", "del", "local", _ip,
                        "dev", _iface, "table", "local",
                    ],
                    capture_output=True, text=True, timeout=5,
                )
                _rm_ok = (_rm.returncode == 0)
                _rm_rc = _rm.returncode
                _rm_err = (_rm.stderr or "").strip()
            except Exception as _rm_exc:
                _rm_err = str(_rm_exc)
            if _rm_ok:
                logger.warning(
                    f"[ARP MONITOR] LOCAL-TABLE GHOST auto-cleaned: "
                    f"`local {_ip} dev {_iface}` was in table local "
                    f"but {_ip} is NOT on {_iface}. Kernel would "
                    f"drop incoming packets with src={_ip} as "
                    f"martian, silently breaking DHCP relay or any "
                    f"protocol whose peer owns that IP. Removed. "
                    f"v0.5.293 auto-cleanup — earlier ships (v0.5.290) "
                    f"only warned."
                )
            else:
                logger.warning(
                    f"[ARP MONITOR] LOCAL-TABLE GHOST detected but "
                    f"auto-cleanup FAILED: `local {_ip} dev {_iface}` "
                    f"(rc={_rm_rc}, err={_rm_err[:200]!r}). Run "
                    f"manually: `sudo ip route del local {_ip} dev "
                    f"{_iface} table local`. Kernel drops packets "
                    f"with src={_ip} as martian until cleaned."
                )

    def _scan_parent_nic_drift_v6(self) -> None:
        """v0.5.354 (audit dhcpv6-scanner-parity): v6 mirror of
        `_scan_parent_nic_drift`. A pre-v0.5.335 apply (or a hand-
        set anchor) may have landed a v6 pool-subnet address on the
        parent NIC (e.g. `ens2f0np0`) instead of the vlan subif.

        The v6 symptom class mirrors the v4 one — the kernel installs
        a connected route for the /64 in the default VRF via the
        parent NIC. NDP replies for sibling anchors on the vlan subif
        get sent out UNTAGGED via the parent's route, and the switch
        trunk drops them. Operator sees NDP-timeout / no DHCPv6
        transactions with no netgen-side error.

        WARN-only (never auto-delete). Same rationale as the v4
        sister: v6 addresses may have been placed intentionally
        (management, mgmt-plane, etc.). Stop→start on the affected
        DHCP-server device triggers v0.5.352 D6's parent-NIC sweep.
        """
        try:
            devices = self.device_db.get_all_devices()
        except Exception as _exc:
            logger.warning(
                f"[ARP MONITOR] v6 drift scan: get_all_devices "
                f"failed: {_exc}"
            )
            return
        _dhcp_servers = [
            d for d in (devices or [])
            if (d.get("status") == "Running"
                and str(d.get("dhcp_mode") or "").lower() == "server")
        ]
        if not _dhcp_servers:
            logger.debug(
                "[ARP MONITOR] v6 drift scan: no Running DHCP-server "
                "devices; nothing to scan"
            )
            return
        try:
            from utils.dhcp import (
                _collect_ipv6_anchor_candidates,
                _iface_ipv6_addresses,
                _iface_parent,
            )
        except Exception as _imp_exc:
            logger.warning(
                f"[ARP MONITOR] v6 drift scan: cannot import DHCP "
                f"helpers: {_imp_exc}"
            )
            return
        _warned_ifaces: set = set()
        for _dev in _dhcp_servers:
            _dev_id = _dev.get("device_id") or "?"
            _iface = (
                _dev.get("interface")
                or _dev.get("server_interface")
                or ""
            )
            _vlan = str(_dev.get("vlan") or "0").strip()
            if _vlan and _vlan != "0":
                _iface = vlan_interface(_vlan, _dev.get("interface"))
            _iface = (_iface or "").split("@", 1)[0]
            if not _iface:
                continue
            _parent = _iface_parent(_iface, container=None)
            if not _parent:
                continue
            if _parent in _warned_ifaces:
                continue
            _dhcp_cfg = _dev.get("dhcp_config")
            if isinstance(_dhcp_cfg, str):
                try:
                    import json as _json
                    _dhcp_cfg = _json.loads(_dhcp_cfg)
                except Exception:
                    _dhcp_cfg = {}
            if not isinstance(_dhcp_cfg, dict):
                _dhcp_cfg = {}
            try:
                _candidates = _collect_ipv6_anchor_candidates(_dhcp_cfg)
            except Exception:
                _candidates = set()
            if not _candidates:
                continue
            try:
                _parent_ips = _iface_ipv6_addresses(_parent, container=None)
            except Exception:
                _parent_ips = []
            _candidate_ips = {ip for ip, _pfx in _candidates}
            _orphans = [
                (ip, pfx) for ip, pfx in _parent_ips
                if ip in _candidate_ips
            ]
            if _orphans:
                _orphan_str = ", ".join(f"{ip}/{pfx}" for ip, pfx in _orphans)
                logger.warning(
                    f"[ARP MONITOR] v0.5.354 v6 DRIFT: parent NIC "
                    f"{_parent} carries v6 anchor IP(s) that belong "
                    f"on subif {_iface} (device {_dev_id}): "
                    f"{_orphan_str}. NDP replies for sibling v6 "
                    f"anchors route via the parent's connected /64 "
                    f"and the switch trunk drops them UNTAGGED. Fix: "
                    f"stop→start the DHCP-server device (triggers "
                    f"v0.5.352 D6 parent-NIC sweep). Manual: "
                    f"'sudo ip -6 addr del <ip>/<pfx> dev {_parent}'."
                )
                _warned_ifaces.add(_parent)

    def _scan_local_table_drift_v6(self) -> None:
        """v0.5.354 (audit dhcpv6-scanner-parity): v6 mirror of
        `_scan_local_table_drift`. v0.5.352 D1/D2 installs
        ``local <ip>/128 dev <iface> table local`` on every v6
        anchor. When the address is later removed (manual
        `ip -6 addr del`, or a pre-v0.5.352 `_remove_ipv6_address`
        that lacked the paired cleanup), the kernel does NOT auto-
        remove the application-installed local host route. The
        ghost `/128` persists — kernel treats the IP as netgen's
        own → drops any inbound packet with src=<ip> as martian
        → silently breaks DHCPv6 relay or any protocol whose peer
        owns that IP.

        AUTO-DELETE + WARN (matches v0.5.293 v4 policy). An
        application-installed v6 local host route whose IP isn't on
        the interface is by definition broken kernel state with no
        legitimate use case.

        Safety guards mirror v0.5.293's v4 shape:
        - `lo` is kernel-managed for v6 (`::1/128` etc.) — skip.
        - Skip CIDR-notation `local` entries (subnet-shaped v6
          `local` routes are rare admin-installed NDP-proxy shapes
          and MUST NOT be auto-deleted).
        - Only touch `/128` host routes (or bare host `local` lines
          without an explicit prefix).
        """
        try:
            _res = subprocess.run(
                ["ip", "-6", "route", "show", "table", "local"],
                capture_output=True, text=True, timeout=5,
            )
        except Exception as _exc:
            logger.debug(
                f"[ARP MONITOR] v6 local-table drift scan: "
                f"ip -6 route show failed: {_exc}"
            )
            return
        _out = (_res.stdout or "")
        # Parse `local <ip>[/128] dev <iface> ...`
        _ghosts = []
        for _line in _out.splitlines():
            _tokens = _line.strip().split()
            if len(_tokens) < 4 or _tokens[0] != "local":
                continue
            try:
                _dev_idx = _tokens.index("dev")
            except ValueError:
                continue
            if _dev_idx + 1 >= len(_tokens):
                continue
            _ip_field = _tokens[1]
            _iface = _tokens[_dev_idx + 1]
            if _iface == "lo":
                continue
            # Accept only bare host or explicit /128 form. Anything
            # with a different prefix is a subnet-shaped `local`
            # entry that must not be auto-deleted.
            if "/" in _ip_field:
                _ip, _, _pfx = _ip_field.partition("/")
                if _pfx != "128":
                    continue
            else:
                _ip = _ip_field
            # Skip link-local addresses (`fe80::/10`) — kernel
            # manages those; auto-deleting is destructive.
            import ipaddress as _ipa
            try:
                if _ipa.IPv6Address(_ip).is_link_local:
                    continue
            except (ValueError, _ipa.AddressValueError):
                continue
            # Check whether _ip is currently on _iface.
            try:
                _addr = subprocess.run(
                    ["ip", "-6", "-o", "addr", "show", "dev", _iface],
                    capture_output=True, text=True, timeout=3,
                )
                _addr_out = (_addr.stdout or "")
            except Exception:
                continue
            # `inet6 <ip>/<pfx>` — grep for the ip followed by /
            if f" {_ip}/" not in _addr_out:
                _ghosts.append((_ip, _iface))
        if not _ghosts:
            logger.debug(
                "[ARP MONITOR] v6 local-table drift scan: no ghosts"
            )
            return
        for _ip, _iface in _ghosts:
            _rm_ok = False
            _rm_err = ""
            _rm_rc = -1
            try:
                _rm = subprocess.run(
                    [
                        "ip", "-6", "route", "del", "local", f"{_ip}/128",
                        "dev", _iface, "table", "local",
                    ],
                    capture_output=True, text=True, timeout=5,
                )
                _rm_ok = (_rm.returncode == 0)
                _rm_rc = _rm.returncode
                _rm_err = (_rm.stderr or "").strip()
            except Exception as _rm_exc:
                _rm_err = str(_rm_exc)
            if _rm_ok:
                logger.warning(
                    f"[ARP MONITOR] v0.5.354 V6 LOCAL-TABLE GHOST "
                    f"auto-cleaned: `local {_ip}/128 dev {_iface}` "
                    f"was in v6 table local but {_ip} is NOT on "
                    f"{_iface}. Kernel would drop packets with "
                    f"src={_ip} as martian, silently breaking DHCPv6 "
                    f"relay or any v6 protocol whose peer owns that "
                    f"IP. Removed."
                )
            else:
                logger.warning(
                    f"[ARP MONITOR] v0.5.354 V6 LOCAL-TABLE GHOST "
                    f"detected but auto-cleanup FAILED: `local "
                    f"{_ip}/128 dev {_iface}` (rc={_rm_rc}, "
                    f"err={_rm_err[:200]!r}). Run manually: `sudo "
                    f"ip -6 route del local {_ip}/128 dev {_iface} "
                    f"table local`. Kernel drops packets with "
                    f"src={_ip} as martian until cleaned."
                )

    def _monitor_loop(self):
        """Main monitoring loop."""
        logger.info("[ARP MONITOR] Monitoring loop started")

        # Startup settle: the Flask server in the same process binds on
        # port 5050 a moment after the monitor thread is launched. If we
        # poll immediately we hit `Connection refused` for the first
        # iteration and log it as ERROR even though it's a transient
        # race. Wait a short window to give Flask time to come up.
        if self.stop_event.wait(5):
            return
        self._startup_window_until = time.monotonic() + 25  # tolerate refused for 25s more

        while not self.stop_event.is_set():
            # v0.5.381 (audit monitor U5): capture tick start so we
            # subtract elapsed exec time from the sleep. Pre-fix,
            # `wait(check_interval)` slept after the tick regardless
            # of tick duration, so long passes (100 devices × ping
            # timeout) compounded and the cycle drifted from 10s to
            # 25s+. Now: cycle length stays close to check_interval.
            _tick_start = time.monotonic()
            try:
                # Get all devices that need ARP monitoring
                devices = self._get_arp_devices()

                if devices:
                    logger.info(f"[ARP MONITOR] Checking ARP status for {len(devices)} devices")
                    self._check_arp_status_batch(devices)
                else:
                    logger.debug("[ARP MONITOR] No ARP devices found")

                # Wait for next check interval — drift-corrected.
                _elapsed = time.monotonic() - _tick_start
                _remaining = max(0.1, self.check_interval - _elapsed)
                if self.stop_event.wait(_remaining):
                    break

            except Exception as e:
                logger.error(f"[ARP MONITOR] Error in monitoring loop: {e}")
                # Continue monitoring even if there's an error
                if self.stop_event.wait(5):  # Wait 5 seconds before retrying
                    break

        logger.info("[ARP MONITOR] Monitoring loop ended")
    
    def _get_arp_devices(self) -> List[Dict[str, Any]]:
        """Get all devices that need ARP monitoring."""
        try:
            devices = self.device_db.get_all_devices()
            arp_devices = []
            
            for device in devices:
                # Check if device is running and has IP addresses configured
                if (device.get('status') == 'Running' and 
                    (device.get('ipv4_address') or device.get('ipv6_address'))):
                    arp_devices.append(device)
            
            return arp_devices
            
        except Exception as e:
            logger.error(f"[ARP MONITOR] Error getting ARP devices: {e}")
            return []
    
    def _check_arp_status_batch(self, devices: List[Dict[str, Any]]):
        """Check ARP status for multiple devices in parallel."""
        try:
            with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
                # Submit all ARP status check tasks
                future_to_device = {
                    executor.submit(self._check_single_device_arp_status, device): device 
                    for device in devices
                }
                
                # Process completed tasks
                for future in as_completed(future_to_device):
                    device = future_to_device[future]
                    try:
                        arp_status = future.result()
                        if arp_status:
                            self._update_device_arp_status(device['device_id'], arp_status)
                    except Exception as e:
                        logger.error(f"[ARP MONITOR] Error checking ARP status for device {device['device_id']}: {e}")
                        
        except Exception as e:
            logger.error(f"[ARP MONITOR] Error in batch ARP status check: {e}")
    
    def _check_single_device_arp_status(self, device: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Check ARP status for a single device."""
        device_id = device['device_id']
        
        try:
            # Call the server's ARP status API
            response = own_calls.get(
                f"{self.server_url}/api/device/arp/{device_id}",
                timeout=10
            )
            
            if response.status_code == 200:
                data = response.json()
                
                # Extract ARP status information
                arp_status = {
                    'arp_resolved': data.get('arp_resolved', False),
                    'arp_ipv4_resolved': data.get('arp_ipv4_resolved', False),
                    'arp_ipv6_resolved': data.get('arp_ipv6_resolved', False),
                    'arp_gateway_resolved': data.get('arp_gateway_resolved', False),
                    'arp_status': data.get('arp_status', 'Unknown'),
                    'last_check': datetime.now(timezone.utc).isoformat(),
                    'details': data.get('details', {})
                }
                
                return arp_status
            else:
                logger.warning(f"[ARP MONITOR] Failed to get ARP status for device {device_id}: {response.status_code}")
                return None
                
        except requests.exceptions.RequestException as e:
            # During the first few seconds after netgen-server starts,
            # Flask hasn't bound :5050 yet → ConnectionRefused. Don't
            # spam the log with ERROR for that — downgrade to debug
            # while still inside the startup window.
            is_startup_blip = (
                isinstance(e, requests.exceptions.ConnectionError)
                and time.monotonic() < getattr(self, "_startup_window_until", 0)
            )
            if is_startup_blip:
                logger.debug(f"[ARP MONITOR] startup-window connection-refused for {device_id}; ignoring")
            else:
                logger.error(f"[ARP MONITOR] Network error checking ARP status for device {device_id}: {e}")
            return None
        except Exception as e:
            logger.error(f"[ARP MONITOR] Error checking ARP status for device {device_id}: {e}")
            return None
    
    def _update_device_arp_status(self, device_id: str, arp_status: Dict[str, Any]):
        """Update ARP status in the database.

        v0.5.262 (audit ARP-4 + ARP-7): the 4 writes below (device
        statistics, devices row, event log, state transition) each
        hold their own connection + transaction. Interleaved writers
        (monitor + on-demand refresh for the same device) can leave
        torn state where the two tables disagree. Serialize per
        device_id so a single writer completes its 4 steps before
        another starts.
        """
        _lock = _arp_write_lock_for(device_id)
        with _lock:
            try:
                # Update device statistics
                self.device_db.update_device_statistics(device_id, {
                    'arp_resolved': arp_status['arp_resolved'],
                    'arp_ipv4_resolved': arp_status['arp_ipv4_resolved'],
                    'arp_ipv6_resolved': arp_status['arp_ipv6_resolved'],
                    'arp_gateway_resolved': arp_status['arp_gateway_resolved'],
                    'last_arp_check': arp_status['last_check']
                })

                # Update main devices table with ARP status
                self.device_db.update_device(device_id, {
                    'arp_ipv4_resolved': arp_status['arp_ipv4_resolved'],
                    'arp_ipv6_resolved': arp_status['arp_ipv6_resolved'],
                    'arp_gateway_resolved': arp_status['arp_gateway_resolved'],
                    'arp_status': arp_status['arp_status'],
                    'last_arp_check': arp_status['last_check']
                })

                # v0.5.262 (audit ARP-10): dedup log_device_event —
                # only write when arp_status actually changed since
                # the last logged event for this device_id. Pre-fix
                # this fired every 30 s per device regardless of
                # state, dominating device_events table growth.
                current_status = arp_status.get('arp_status') or "Unknown"
                with _LAST_ARP_STATUS_LOGGED_LOCK:
                    _prev_logged = _LAST_ARP_STATUS_LOGGED.get(device_id)
                    _should_log = _prev_logged != current_status
                    if _should_log:
                        _LAST_ARP_STATUS_LOGGED[device_id] = current_status
                if _should_log:
                    self.device_db.log_device_event(device_id, "arp_status_check", {
                        'arp_resolved': arp_status['arp_resolved'],
                        'arp_ipv4_resolved': arp_status['arp_ipv4_resolved'],
                        'arp_ipv6_resolved': arp_status['arp_ipv6_resolved'],
                        'arp_gateway_resolved': arp_status['arp_gateway_resolved'],
                        'arp_status': arp_status['arp_status'],
                        'details': arp_status['details'],
                        'transition_from': _prev_logged,
                    })

                # Per-protocol state-history timeline (de-dup'd against last row).
                try:
                    self.device_db.add_state_transition(
                        device_id,
                        "arp",
                        arp_status.get('arp_status') or "Unknown",
                        detail={
                            "ipv4": arp_status.get('arp_ipv4_resolved'),
                            "ipv6": arp_status.get('arp_ipv6_resolved'),
                            "gateway": arp_status.get('arp_gateway_resolved'),
                        },
                    )
                except Exception as _e:
                    logger.debug(f"[ARP MONITOR] state-history insert skipped: {_e}")

                logger.debug(f"[ARP MONITOR] Updated ARP status for device {device_id}: {arp_status['arp_status']}")

            except Exception as e:
                logger.error(f"[ARP MONITOR] Error updating ARP status for device {device_id}: {e}")
    
    def force_check_all(self):
        """Force an immediate ARP status check for all devices."""
        if not self.is_running:
            logger.warning("[ARP MONITOR] Monitor is not running, cannot force check")
            return
        
        devices = self._get_arp_devices()
        if devices:
            logger.info(f"[ARP MONITOR] Force checking ARP status for {len(devices)} devices")
            self._check_arp_status_batch(devices)
        else:
            logger.info("[ARP MONITOR] No devices found for ARP force check")
    
    def get_status(self) -> Dict[str, Any]:
        """Get current monitor status."""
        return {
            "is_running": self.is_running,
            "check_interval": self.check_interval,
            "max_workers": self.max_workers,
            "server_url": self.server_url,
            "thread_alive": self.monitor_thread.is_alive() if self.monitor_thread else False
        }
