# utils/dpdk_tx_worker.py
# DPDK tx_worker launcher + stream sync for OSTG.
from __future__ import annotations

import functools
import ipaddress
import json
import math
import os
import platform
import re
import select
import shlex
import shutil
import signal
import subprocess
import logging
import threading
import time
from typing import Optional, Dict, Any, List

from utils import udp_ports
from utils.at_once import KEEP

LOG = logging.getLogger("dpdk_tx_worker")

# Where install_dpdk.sh puts netgen's DPDK when the usual place has one of
# somebody else. pkg-config doesn't look there by itself.
OWN_DPDK_PC_DIR = f"/opt/netgen-dpdk/lib/{platform.machine()}-linux-gnu/pkgconfig"


# Linux doesn't know a card any more while DPDK has it. The server notes its
# name before: {address: {"name", "speed_mbps", ...}} ...
BIND_HISTORIES = (
    "/var/lib/netgen-server/admin_bind_history.json",
    "/tmp/netgen_admin_bind_history.json",
)
# ... and for the cards that are bound again when the server starts,
# {"binds": [{"pci", "iface_name", ...}]}.
BIND_REGISTRY = "/etc/netgen/dpdk-interfaces.json"

# DPDK makes a folder here for each program that it starts.
DPDK_RUN_DIR = "/var/run/dpdk"

# DPDK uses the cards of NVIDIA and Microsoft while Linux has them. All others
# (Intel, Broadcom, virtio, ...) have to be bound first.
WORK_WITH_LINUX = ("0x15b3", "0x1414")

# The first tx_worker builds a frame in one buffer of this size.
ONE_BUFFER = 2048
# So long, besides 3 s, a card may take to close when a stream is stopped
CLOSE_SECS = 6.5


def pkg_config_env() -> Dict[str, str]:
    """The environment to ask pkg-config about DPDK with: it answers with
    netgen's own DPDK if there is one, else with that of the server."""
    env = os.environ.copy()
    env["PKG_CONFIG_PATH"] = ":".join(
        filter(None, [OWN_DPDK_PC_DIR, env.get("PKG_CONFIG_PATH")]))
    return env


def resolve_dpdk_ld_library_path(current_ld_path: str = "") -> str:
    """Discover DPDK library directories and prepend them to
    ``current_ld_path`` (":"-joined), returning the merged value.

    Without it tx_worker dies with ``error while loading shared
    libraries: librte_ethdev.so.XX`` on any host where the DPDK libs
    aren't on the default search path (e.g. after ``install_dpdk.sh``).

    Returns "" if nothing was found AND ``current_ld_path`` was empty
    — caller decides whether to LOG.warning or silently proceed.
    """
    dpdk_lib_paths: list = []

    # Method 1: pkg-config
    try:
        pkg_config_paths = [
            OWN_DPDK_PC_DIR,
            "/usr/local/lib/x86_64-linux-gnu/pkgconfig",
            "/usr/local/lib/pkgconfig",
            "/usr/lib/x86_64-linux-gnu/pkgconfig",
            "/usr/lib/pkgconfig",
        ]
        for pc_path in pkg_config_paths:
            if os.path.exists(pc_path):
                env_pc = os.environ.copy()
                env_pc["PKG_CONFIG_PATH"] = f"{pc_path}:{env_pc.get('PKG_CONFIG_PATH', '')}"
                result = subprocess.run(
                    ["pkg-config", "--variable=libdir", "libdpdk"],
                    env=env_pc, capture_output=True, text=True, timeout=2,
                )
                if result.returncode == 0:
                    libdir = result.stdout.strip()
                    if libdir and os.path.exists(libdir) and libdir not in dpdk_lib_paths:
                        dpdk_lib_paths.append(libdir)
                        LOG.debug("[dpdk] Found DPDK libdir via pkg-config: %s", libdir)
                    break
    except Exception as e:
        LOG.debug("[dpdk] pkg-config method failed: %s", e)

    # Method 2: common locations
    common_paths = [
        "/usr/local/lib/x86_64-linux-gnu",
        "/usr/local/lib",
        "/usr/lib/x86_64-linux-gnu",
        "/usr/lib",
    ]
    for lib_path in common_paths:
        if os.path.exists(lib_path):
            try:
                files = os.listdir(lib_path)
                if any(f.startswith("librte_") and f.endswith(".so") or ".so." in f for f in files):
                    if lib_path not in dpdk_lib_paths:
                        dpdk_lib_paths.append(lib_path)
                        LOG.debug("[dpdk] Found DPDK libraries in: %s", lib_path)
            except Exception:
                pass

    # Method 3: ldconfig
    try:
        result = subprocess.run(
            ["ldconfig", "-p"], capture_output=True, text=True, timeout=2,
        )
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                if "librte_ethdev.so" in line:
                    parts = line.split("=>")
                    if len(parts) == 2:
                        lib_file = parts[1].strip()
                        lib_dir = os.path.dirname(lib_file)
                        if lib_dir and os.path.exists(lib_dir) and lib_dir not in dpdk_lib_paths:
                            dpdk_lib_paths.append(lib_dir)
                            LOG.debug("[dpdk] Found DPDK library via ldconfig: %s", lib_dir)
                            break
    except Exception as e:
        LOG.debug("[dpdk] ldconfig method failed: %s", e)

    merged = current_ld_path or ""
    for lib_path in dpdk_lib_paths:
        if lib_path not in merged:
            merged = f"{lib_path}:{merged}" if merged else lib_path
    return merged


# ------------------------- Public API -------------------------

def _resolve_stream_name(stream_data, interface, stream_id):
    ps = (stream_data.get("protocol_selection") or {}) or {}
    for k in ("name", "stream_name", "display_name", "title"):
        v = stream_data.get(k)
        if v:
            return str(v)
    for k in ("name", "stream_name"):
        v = ps.get(k)
        if v:
            return str(v)
    port = stream_data.get("port") or interface
    l4 = (stream_data.get("L4") or ps.get("L4") or "Any")
    sid = (str(stream_id) or "")[:8]
    return f"{port} / {l4} [{sid}]"


def should_use_dpdk(stream_data: Dict[str, Any]) -> bool:
    """
    Decide whether this stream should be driven by the DPDK backend.
    Convention: engine == 'dpdk' OR any of: dpdk_enable, dpdk, use_dpdk (truthy / 'true'/'1'/etc).
    Supports flags under protocol_selection as well.

    NB: this only checks the *opt-in* flags. For the full decision including
    whether the stream is *compatible* with the tx_worker, use
    ``resolve_engine()`` below — that's what the launcher should be calling.
    """
    if not isinstance(stream_data, dict):
        return False

    ps = stream_data.get("protocol_selection", {}) or {}
    engine = str(stream_data.get("engine") or ps.get("engine") or "").strip().lower()
    if engine == "dpdk":
        return True

    for key in ("dpdk_enable", "dpdk", "use_dpdk"):
        v = stream_data.get(key)
        if v is None:
            v = ps.get(key)
        if isinstance(v, str) and v.strip().lower() in ("1", "true", "yes", "on"):
            return True
        if bool(v):
            return True
    return False


def dpdk_compatibility_check(stream_data: Dict[str, Any],
                             long_frames: Optional[bool] = None) -> Optional[str]:
    """Return None if the stream can run through the tx_worker C binary,
    or a short human-readable reason string explaining why it can't.

    The tx_worker today supports:
      * L3: IPv4 only (no IPv6, no ARP)
      * L4: UDP only (no TCP / ICMP / IGMP / RoCEv2 / UEC …)
      * Single 802.1Q tag OR untagged (no 802.1ad QinQ)
      * No MPLS / SR-MPLS label stack (only kernel-emitted MPLS works)
      * No PCAP file
      * Frames up to 2,048 bytes, until a newer program is installed

    What it sends in a simpler way than asked is in dpdk_leaves_out().

    Anything outside that envelope silently falls back to Scapy inside the
    launcher — which means the operator sees DPDK enabled in the dialog
    but the wire-side runs at Scapy speed and they wonder why. We surface
    the reason here so the start response can hand it back to the GUI.

    Takes the stream dict as the server stores it, returns None or a string.
    ``long_frames``: whether the server's tx_worker sends frames above 2,048
    bytes ("tx_worker_long_frames" in /api/dpdk/status). None looks at the one
    on this computer.
    """
    if not isinstance(stream_data, dict):
        return None
    ps = stream_data.get("protocol_selection") or {}

    def _get(key, default=None):
        v = stream_data.get(key)
        if v in (None, ""):
            v = ps.get(key, default)
        return v

    # ── L4: UDP only ────────────────────────────────────────────────
    l4 = str(_get("L4") or _get("l4") or "").strip().upper()
    # Some streams encode the L4 inside protocol_selection['L4'] as
    # "UDP" / "TCP" / "ICMP" / "Any". "Any" is treated as UDP for
    # compatibility (the tx_worker default), so it's OK.
    if l4 == "NONE":
        return "DPDK tx_worker is UDP-only; this stream has no UDP"
    if l4 and l4 not in ("UDP", "ANY", ""):
        return f"DPDK tx_worker is UDP-only; this stream uses {l4}"

    # ── L3: IPv4 only ───────────────────────────────────────────────
    l3 = str(_get("L3") or _get("l3") or "IPv4").strip().upper()
    if l3 in ("IPV6", "IP6"):
        return "DPDK tx_worker is IPv4-only; IPv6 streams fall back to Scapy"
    if l3 == "ARP":
        return "DPDK tx_worker is IPv4-only; ARP streams fall back to Scapy"

    # ── PCAP ────────────────────────────────────────────────────────
    from utils.pcap import settings_of
    if settings_of(stream_data):
        return "DPDK tx_worker can't send a PCAP file; Scapy sends it"

    # ── MPLS / SR-MPLS not supported (kernel-side MPLS works, but
    #    tx_worker can't build MPLS headers itself) ──────────────────
    # The window keeps a label for every stream; L2 says if it is sent.
    if str(_get("L2") or "").strip().upper() == "MPLS":
        return ("DPDK tx_worker doesn't build MPLS headers; "
                "MPLS streams fall back to Scapy")
    mpls_labels = _get("mpls_labels") or stream_data.get("mpls_labels")
    if mpls_labels:
        # Accept both "16001,16002" and [16001, 16002]; both are truthy
        # only when at least one label is set.
        if isinstance(mpls_labels, str):
            non_empty = [s for s in mpls_labels.replace(";", ",").split(",")
                         if s.strip()]
            if non_empty:
                return ("DPDK tx_worker doesn't build MPLS headers; "
                        "SR-MPLS streams fall back to Scapy")
        elif isinstance(mpls_labels, (list, tuple)) and len(mpls_labels) > 0:
            return ("DPDK tx_worker doesn't build MPLS headers; "
                    "SR-MPLS streams fall back to Scapy")

    # Legacy single MPLS label field — same constraint.
    single_label = _get("mpls_label") or stream_data.get("mpls_label")
    if single_label not in (None, "", 0, "0"):
        return ("DPDK tx_worker doesn't build MPLS headers; "
                "MPLS streams fall back to Scapy")

    # ── QinQ (802.1ad outer tag) not supported ─────────────────────
    outer_vlan = _get("outer_vlan_id") or stream_data.get("outer_vlan_id")
    if outer_vlan not in (None, "", 0, "0"):
        try:
            if int(outer_vlan) > 0:
                return ("DPDK tx_worker builds single-VLAN frames only; "
                        "QinQ (802.1ad) streams fall back to Scapy")
        except (TypeError, ValueError):
            pass

    # ── Frame size ──────────────────────────────────────────────────
    size = _frame_size(stream_data)
    if long_frames is None and size > ONE_BUFFER:
        long_frames = sends_long_frames()
    if size > ONE_BUFFER and not long_frames:
        return (f"The DPDK program on this server can't send frames above "
                f"{ONE_BUFFER:,} bytes; this stream has {size:,}")

    return None


def dpdk_leaves_out(stream_data: Dict[str, Any]) -> List[str]:
    """What tx_worker doesn't do for this stream, although Scapy would: short
    names for the user. It still sends; what it can't send at all is in
    dpdk_compatibility_check()."""
    if not isinstance(stream_data, dict):
        return []
    ps = stream_data.get("protocol_selection") or {}
    pd = stream_data.get("protocol_data") or {}

    def _fields(name):
        fields = pd.get(name)
        return fields if isinstance(fields, dict) else {}

    def _number(value, default):
        try:
            return int(str(value).strip())
        except ValueError:
            return default

    def _is(value, default):
        """Whether a field is empty or has its default value."""
        return str(value or "").strip().lower() in ("", default)

    ipv4, udp, vlan, mac = map(_fields, ("ipv4", "udp", "vlan", "mac"))
    out = []

    sizes = str(ps.get("frame_type") or stream_data.get("frame_type") or "")
    if sizes in ("Random", "IMIX"):
        out.append(f"{sizes} frame sizes (each frame has "
                   f"{_frame_size(stream_data):,} bytes)")
    if _number(ipv4.get("ipv4_ttl"), 64) != 64:
        out.append("TTL")

    mode = ipv4.get("tos_dscp_mode")
    if mode == "DSCP":
        marked = not _is(ipv4.get("ipv4_dscp"), "cs0") and \
            _number(ipv4.get("ipv4_dscp"), 1) != 0
    elif mode == "Custom":
        marked = _number(ipv4.get("ipv4_custom_tos"), 0) != 0
    else:
        marked = not _is(ipv4.get("ipv4_tos"), "routine")
    if marked or (mode != "Custom"
                  and not _is(ipv4.get("ipv4_ecn"), "not-ect")):
        out.append("DSCP/ToS")
    if ipv4.get("ipv4_df"):
        out.append("Don't Fragment")
    if ipv4.get("ipv4_mf") or _number(ipv4.get("ipv4_fragment_offset"), 0):
        out.append("fragments")
    if _number(ipv4.get("ipv4_identification"), 0):
        out.append("IP identification")

    if _resolve_l2_l3_l4(stream_data)["vlan_id"] is not None:
        if _number(vlan.get("vlan_priority"), 0) or \
                _number(vlan.get("vlan_cfi_dei"), 0):
            out.append("VLAN priority")
        overrides = stream_data.get("override_settings") or {}
        if overrides.get("override_vlan_tpid") and str(
                vlan.get("vlan_tpid") or "81 00").replace(" ", "") != "8100":
            out.append("VLAN TPID")
        if vlan.get("vlan_increment") and \
                _number(vlan.get("vlan_increment_count"), 1) > 1:
            out.append("VLAN increment")

    if any(not _is(mac.get(f"mac_{end}_mode"), "fixed")
           for end in ("source", "destination")):
        out.append("MAC address increment")
    # tx_worker counts up by one.
    changes = [ipv4.get(f"ipv4_{end}_mode") for end in ("source", "destination")]
    if any(str(m or "").lower() in ("decrement", "random") for m in changes):
        out.append("Random or Decrement of the IP address (it counts up)")
    counts = _resolve_count_flags(stream_data)
    for fields, names, what in (
            (ipv4, {"--src-ip-count": "ipv4_source_increment_step",
                    "--dst-ip-count": "ipv4_destination_increment_step"},
             "IP address step"),
            (udp, {"--src-port-count": "udp_source_port_step",
                   "--dst-port-count": "udp_destination_port_step"},
             "UDP port step")):
        if any(flag in counts and _number(fields.get(key), 1) != 1
               for flag, key in names.items()):
            out.append(f"{what} (it is 1)")

    payload = str(ps.get("Payload") or stream_data.get("Payload") or "")
    data = _fields("payload_data").get("payload_data")
    if payload in ("Pattern", "From File") or str(data or "").strip():
        out.append("payload")
    preset = str(udp.get("udp_preset") or "").lower()
    if udp.get("udp_bootp_enabled") or "dhcp" in preset or \
            preset.startswith("bootp"):
        out.append("DHCP content")
    return out


def resolve_actual_tx_cores(stream_data: Dict[str, Any],
                            interface: str) -> "tuple[int, bool]":
    """Pure-function pre-flight tx_cores resolver — returns
    ``(value, was_auto_picked)``.

    Mirrors the logic inside ``run_stream``: take the operator's
    explicit ``dpdk_tx_cores`` if set; otherwise, when "Line Rate" is
    requested (pps == 0), derive a value from the link speed so a
    single-queue worker doesn't bottleneck a 400G NIC.

    Lives next to ``resolve_engine`` so the start endpoint can include
    the chosen value in its response — operators no longer have to
    grep journalctl to find out whether their ``TX Cores: 1`` setting
    was overridden by the auto-pick. v0.2.77.

    Raises ValueError for a rate that can't be used.
    """
    frame_size = _frame_size(stream_data)
    # v0.5.253 (audit DPDK-2): plumb iface + frame_size into
    # _resolve_target_pps so Load-% math uses the real link speed.
    pps = _resolve_target_pps(stream_data, iface=interface, frame_size=frame_size)
    return _tx_cores_for(stream_data, interface, pps, frame_size)


def _tx_cores_for(stream_data, interface, pps, frame_size) -> "tuple[int, bool]":
    """(number of TX cores, whether netgen picked it)"""
    tx_cores = _resolve_tx_cores(stream_data)
    if pps == 0:
        if interface and not _user_specified_tx_cores(stream_data):
            auto = _auto_tx_cores_for_line_rate(interface, frame_size)
            if auto > tx_cores:
                return auto, True
        return tx_cores, False
    if not _user_specified_tx_cores(stream_data):
        # Half as much again: a core sends less on some cards.
        tx_cores = cores_for(pps * 3 // 2, frame_size)
        return tx_cores, tx_cores > 1
    # tx_worker shares the rate out. A core that gets 0 of it sends as fast
    # as it can.
    return min(tx_cores, pps), False


def cores_for(pps: int, frame_size: int) -> int:
    """How many cores send this rate: 1, 2, 4, 8, 12 or 16.

    Per-core ceilings calibrated on Mellanox CX-7 + EPYC:
      <=128B:  4.5 Mpps/core   (CPU-bound for tiny pkts)
      <=512B:  4.3 Mpps/core
      else:    4.1 Mpps/core   (mempool/PCIe-bound for large pkts)"""
    per_core = core_reaches(frame_size)
    return next((n for n in (1, 2, 4, 8, 12) if n * per_core >= pps), 16)


def core_reaches(frame_size: int) -> int:
    return 4_500_000 if frame_size <= 128 else 4_300_000 if frame_size <= 512 else 4_100_000


def resolve_engine(stream_data: Dict[str, Any],
                   interface: Optional[str] = None) -> "tuple[str, Optional[str]]":
    """Synchronous pre-flight engine decision. With the TX port it is final:
    some ports can't be used with DPDK.

    Returns ``(engine, fallback_reason)``:
      * ``("dpdk", None)``  — user opted in AND the stream is compatible
      * ``("scapy", None)`` — user didn't opt in (the common case)
      * ``("scapy", reason)`` — user opted in but the stream is incompatible

    Use this in both the REST start handler (to put the decision into the
    response) and the worker thread (so they pick the same engine). The
    ``reason`` is operator-friendly English suitable for the GUI to show
    in a toast / column tooltip.
    """
    if not should_use_dpdk(stream_data):
        return "scapy", None
    reason = dpdk_compatibility_check(stream_data)
    if reason is None and interface:
        reason = why_not_on_port(interface)
    if reason is None:
        return "dpdk", None
    return "scapy", reason


def unknown_card(interface: str) -> str:
    """The text for a port of which nobody knows the card."""
    return (f"netgen doesn't know which card {interface} is; bind it with "
            f"Setup DPDK, or give it back to Linux")


def why_not_on_port(interface: str) -> Optional[str]:
    """Why DPDK can't use this port, or None. Without the address of the card,
    its programs would take the first card that they find."""
    from utils import dpdk_bind_safety
    bdf = _iface_to_bdf(interface)
    if not bdf:
        if os.path.exists(f"{dpdk_bind_safety.SYS_NET}/{interface}"):
            return (f"DPDK can't use {interface}: it isn't a network card "
                    f"of its own")
        return unknown_card(interface)
    if _pci_vendor(bdf) not in (*WORK_WITH_LINUX, "") and \
            not dpdk_bind_safety.held_by_dpdk(bdf):
        return (f"DPDK can't use {interface} yet: "
                f"bind it first with Setup DPDK")
    return None


def run_stream(
    stream_data: Dict[str, Any],
    interface: str,
    stop_event,
    tracker,
    *,
    dpdk_corelist: Optional[str] = None,
    tx_worker_bin: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
) -> int:
    """
    Launch the DPDK tx_worker for this stream and keep StreamTracker in sync.
    Returns the tx_worker exit code (0 on success). When it could not send,
    the stream gets the reason as "last_error".

    Required tracker methods:
      - update_tx_by_id(interface, stream_id)
      - get_tx_count_by_id(interface, stream_id)
      - find_stream_by_id(interface, stream_id)     [not required here but commonly present]
      - remove_stream_by_id(interface, stream_id)   [not required here but commonly present]

    stop_event: threading.Event-like with .is_set()
    """
    # Ensure a truly unique stream_id (never derive from name)
    sid = stream_data.get("stream_id")
    if not sid or not str(sid).strip():
        sid = _uuid()
        # Persist back so the rest of the pipeline sees the same id
        try:
            stream_data["stream_id"] = sid
        except Exception:
            pass
    stream_id = str(sid)

    stream_name = _resolve_stream_name(stream_data, interface, stream_id)
    LOG.info("DPDK backend starting for stream '%s' (id=%s) on %s", stream_name, stream_id, interface)

    fields = _resolve_l2_l3_l4(stream_data)
    wrong = wrong_value(stream_data)
    if wrong:
        LOG.error("[dpdk] stream '%s' not started: %s", stream_name, wrong)
        _tell(tracker, interface, stream_id, wrong)
        return 2

    # Pick device & NUMA
    reason = why_not_on_port(interface)
    if reason:
        LOG.error("[dpdk] stream '%s' not started: %s", stream_name, reason)
        _tell(tracker, interface, stream_id, reason)
        return 4
    bdf = _iface_to_bdf(interface)
    numa = _bdf_numa_node(bdf)

    # Resolve target rate first — needed below to decide whether to
    # pick the number of cores.
    # v0.5.253 (audit DPDK-2): pass iface + frame_size so Load-% math
    # scales off the real link speed, not the historical 1 GbE baseline.
    vlan_id = fields["vlan_id"]
    frame_size = int(fields["frame_size"] or 64)
    try:
        pps = _resolve_target_pps(stream_data, iface=interface, frame_size=frame_size)
    except ValueError as e:
        LOG.error("[dpdk] stream '%s' not started: %s", stream_name, e)
        _tell(tracker, interface, stream_id, str(e))
        return 5

    # Multi-queue scaling: tx_cores TX queues = tx_cores worker threads.
    # EAL needs (1 main + tx_cores workers) lcores total.
    tx_cores, auto_picked = _tx_cores_for(stream_data, interface, pps, frame_size)
    if auto_picked:
        LOG.info("[dpdk] auto-picked tx_cores=%d for %s (frame=%dB)", tx_cores, interface, frame_size)

    # Resolve tx_worker binary (env → packaged → relative fallbacks)
    bin_path = tx_worker_bin or _resolve_tx_worker_bin()
    if not bin_path or not os.path.exists(bin_path):
        LOG.error("[dpdk] tx_worker binary not found at %s", bin_path)
        _tell(tracker, interface, stream_id, "The DPDK program tx_worker is "
              "not on this server. Install DPDK first.")
        return 3
    try:
        os.chmod(bin_path, 0o755)
    except Exception:
        pass
    no_udp_csum = bool(stream_data.get("no_udp_csum", False))
    mem_channels = str(stream_data.get("dpdk_mem_channels") or os.environ.get("DPDK_MEM_CHANNELS") or "4")

    # duration
    duration_seconds = _resolve_duration_seconds(stream_data)

    # Warn if not UDP (worker is UDP-only)
    l4 = (stream_data.get("L4") or stream_data.get("protocol_selection", {}).get("L4") or "").strip().upper()
    if l4 and l4 != "UDP":
        LOG.warning("[dpdk] tx_worker is UDP-only (requested L4=%s) — proceeding with UDP.", l4)

    # Unique EAL file-prefix to avoid collisions across concurrent workers
    file_prefix = _file_prefix(stream_id, interface)
    LOG.debug("[dpdk] using file-prefix: %s", file_prefix)

    # A Broadcom card can still have resources of its last user, and then the
    # start of DPDK fails. DPDK has it here, see why_not_on_port(): a reset
    # would cut Linux off.
    user = other_user_of(bdf, stream_id, getattr(tracker, "active_streams", ()))
    if user:
        LOG.error("[dpdk] stream '%s' not started: %s", stream_name, user)
        _tell(tracker, interface, stream_id, in_use(interface, user))
        return 6
    if _pci_vendor(bdf) == "0x14e4":
        _reset_card(bdf)

    asked = dpdk_corelist or str(stream_data.get("dpdk_corelist") or "")
    corelist, shared = take_cores(stream_id, lambda taken: asked or _pick_corelist_on_node(
        numa, 1 + tx_cores, taken, may_be_fewer=auto_picked))

    # Build command
    # On mlx5 you should *not* bind to vfio; passing -a <BDF> with kernel driver is fine.
    cmd = [bin_path, "-l", str(corelist), "-n", mem_channels,
           "--file-prefix", file_prefix,
           "--huge-unlink",     # else its huge pages stay taken after its end
           "-a", bdf]
    cmd += ["--",
            "--src-mac", fields["src_mac"], "--dst-mac", fields["dst_mac"],
            "--src-ip", str(fields["src_ip"]), "--dst-ip", str(fields["dst_ip"]),
            "--src-port", str(fields["udp_sport"]), "--dst-port", str(fields["udp_dport"]),
            "--size", str(_size_for_worker(stream_data, frame_size, vlan_id)),
            "--pps", str(pps),
            "--stream-id", stream_id]
    if vlan_id is not None:
        cmd += ["--vlan", str(vlan_id)]
    if no_udp_csum:
        cmd += ["--no-udp-csum"]
    if duration_seconds is not None:
        cmd += ["--duration", str(duration_seconds)]
    if "burst" in stream_data:
        try:
            b = int(stream_data["burst"])
            if b > 0:
                cmd += ["--burst", str(b)]
        except Exception:
            pass
    if tx_cores > 1:
        cmd += ["--tx-cores", str(tx_cores)]

    # Per-flow field randomization. Forwards the four "count" knobs so
    # tx_worker can bump src_ip / dst_ip / src_port / dst_port across N
    # packets — required for hashing/RSS tests where the DUT distributes
    # flows by 5-tuple. count=0 or 1 means "fixed" (the default).
    cmd += _resolve_count_flags(stream_data)

    # One-way latency timestamping. When enabled, tx_worker embeds a
    # 16-byte NLAT header at the start of each UDP payload — the
    # latency_sampler.py RX-side tool decodes it and reports min/avg/
    # p50/p99/max one-way latency. Requires payload_len >= 16, so the
    # frame must be big enough (60B frame leaves 18B payload — fits).
    if wants_timestamps(stream_data):
        cmd += ["--enable-timestamps"]

    # Started with others: it waits on its card until all of them are there.
    together = (tracker.find_stream_by_id(interface, stream_id) or {}).get("together")
    waits = together is not None and _can_wait(bin_path)
    if waits:
        cmd += ["--wait"]
    elif together is not None:
        together.is_ready((interface, stream_id))
        together.wait(stop_event)

    # Environment (allow caller to inject EAL/PMD paths etc.)
    child_env = os.environ.copy()
    if env:
        child_env.update(env)

    # Helpful defaults if user didn't set them
    child_env.setdefault("RTE_DISABLE_MEMPOOL_OPS", "1")   # avoids missing shared objs on some hosts

    current_ld_path = child_env.get("LD_LIBRARY_PATH", "")
    merged = resolve_dpdk_ld_library_path(current_ld_path)
    if merged:
        child_env["LD_LIBRARY_PATH"] = merged
        LOG.info("[dpdk] Setting LD_LIBRARY_PATH=%s", merged)
    else:
        LOG.warning("[dpdk] Could not find DPDK library directory. LD_LIBRARY_PATH not set.")

    # Pre-launch orphan sweep. If a previous tx_worker for this same
    # stream_id is still alive (Start clicked twice without a successful
    # Stop, server restart between Start and Stop, etc.), it would keep
    # blasting alongside the new one. The new launcher only tracks its
    # own Popen - the orphan is invisible. Result: switch sees 2x line
    # rate, tracker only follows half, the per-stream rate display is
    # 50% of reality. Catch it here before we Popen.
    try:
        # v0.5.119: anchor the match on `tx_worker` in the binary
        # name. Pre-fix the pattern was just "--stream-id <id>",
        # which also matched the rx_worker because both binaries
        # share that argv. Result: every dpdk-rx start would
        # cleanly die ~165ms after launch because the SAME stream's
        # tx-launch sweep would SIGTERM it as a "stale tx_worker".
        # Operator saw RX=0 + dpdk_rx_worker exit_code=0; no error
        # in stderr because the death was a clean signal handler.
        _pat = f"tx_worker.*--stream-id {stream_id}"
        _check = subprocess.run(["pgrep", "-f", "--", _pat], capture_output=True, text=True, timeout=3)
        if _check.returncode == 0 and _check.stdout.strip():
            _stale_pids = _check.stdout.strip().split()
            LOG.warning(
                "[dpdk] pre-launch: %d stale tx_worker(s) for stream_id=%s "
                "(pids=%s) - terminating before launching new instance",
                len(_stale_pids), stream_id, ",".join(_stale_pids),
            )
            subprocess.run(["pkill", "-TERM", "-f", "--", _pat], capture_output=True, timeout=3)
            import time as _t
            _t.sleep(1.0)
            subprocess.run(["pkill", "-KILL", "-f", "--", _pat], capture_output=True, timeout=3)
    except Exception as _e:
        LOG.debug("[dpdk] pre-launch sweep for %s failed: %s", stream_id, _e)

    # v0.5.169: wrap in `systemd-run --scope --unit=netgen-tx-<sid>`
    # when available. Puts tx_worker in its own cgroup unit so:
    #   * `systemctl stop netgen-tx-<sid>.scope` is a kernel-
    #     guaranteed stop — no pgrep racing, no PID guessing.
    #   * If ostg-server dies, the unit survives but is enumerable
    #     via `systemctl list-units 'netgen-tx-*.scope'`, so the
    #     next-startup reaper finds every previous-session orphan
    #     in one call.
    # Empty prefix on hosts without systemd-run — falls back to the
    # naked Popen (v0.5.168's reactive reap still applies).
    try:
        from utils import systemd_scope
        cmd = systemd_scope.build_systemd_run_prefix(
            role="tx", stream_id=stream_id) + cmd
    except Exception as _e:
        LOG.debug("[dpdk] systemd_scope import failed: %s", _e)

    LOG.info("[dpdk] exec: %s", shlex.join(cmd))
    LOG.info("[dpdk] LD_LIBRARY_PATH=%s", child_env.get("LD_LIBRARY_PATH", "not set"))
    # start_new_session=True puts tx_worker in its own session/process group
    # so we can killpg() the entire group on shutdown — defensive against
    # tx_worker spawning helper subprocesses that otherwise survive as
    # orphans when their parent dies.
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if waits else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=child_env,
            start_new_session=True,
        )
    except Exception:
        give_back_cores(stream_id)
        raise

    # Parse "STAT ..." lines to sync StreamTracker
    # Match: "STAT stream=... tx=123 drop=0 ... tx_cores=2 ..." or
    # "STAT_FINAL stream=... tx=123 drop=0 tx_cores=2"
    stat_re = re.compile(r"^STAT(?:_FINAL)?\s+.*?\bstream=(\S+)\s+tx=(\d+)\s+drop=(\d+)"
                         r"(?:.*?\btx_cores=(\d+))?")
    
    # Track if we've seen any output (to detect immediate failures)
    seen_output = False
    error_lines = []
    progress = _Progress(interface, pps or _compute_line_pps(interface, frame_size), shared)
    told, sent_all = None, False

    # v0.3.2: stdout reader switched from `for line in proc.stdout:`
    # (blocking iteration, can park the thread indefinitely if DPDK
    # EAL hangs on device init) to a poll with a timeout. The poll
    # call wakes every 500 ms even if no data arrives, giving the
    # loop a chance to:
    #   * notice stop_event has been set (operator clicked Stop)
    #   * notice the child process died (proc.poll() != None) and
    #     drain any final output before exiting
    # Pre-v0.3.2 both checks only fired after a line arrived; if EAL
    # was stuck waiting on a never-coming-up vfio-pci device, the
    # operator could not stop the stream without restarting the
    # server. See CHANGELOG for the full audit context.
    def _send():
        try:
            proc.stdin.write(b"\n")
            proc.stdin.close()
        except (OSError, ValueError):       # it was stopped meanwhile
            pass

    def _process_one_line(raw_line):
        """Inner dispatch — extracted so both the poll-based main
        loop AND the drain-on-exit path can use the same routing
        logic for EAL / STAT / generic-error lines."""
        nonlocal seen_output, told, sent_all
        line = raw_line.rstrip()
        if not line:
            return
        seen_output = True
        if waits and line.startswith("READY "):
            together.is_ready((interface, stream_id), _send)
            return
        if line.startswith("EAL:"):
            if _is_eal_error(line):
                error_lines.append(line)
            if "No free" in line and "hugepages" in line:
                LOG.error("[dpdk] %s", line)
                LOG.error("[dpdk] Hugepages not configured. Configure hugepages using:")
                LOG.error("[dpdk]   echo 1024 > /sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages")
                LOG.error("[dpdk]   echo 'vm.nr_hugepages=1024' >> /etc/sysctl.conf")
            elif "No DPDK ports" in line or "No available" in line:
                LOG.error("[dpdk] %s", line)
                LOG.error("[dpdk] Device not bound to DPDK. Bind the device using:")
                LOG.error("[dpdk]   Use 'Bind Interface to DPDK' in the DPDK menu")
            elif "Error" in line or "error" in line or "failed" in line:
                LOG.error("[dpdk] %s", line)
            else:
                LOG.debug("[dpdk] %s", line)
            return
        m = stat_re.search(line)
        if m:
            tx_abs = int(m.group(2))
            current = _safe_get_tx(tracker, interface, stream_id)
            delta = max(tx_abs - current, 0)
            if delta:
                tracker.update_tx_by_id(interface, stream_id, count=delta)
            tracker.worker_dropped(interface, stream_id, int(m.group(3)),
                                   int(m.group(4) or 0))
            if line.startswith("STAT "):
                _keep(tracker, interface, stream_id, "worker_rate", progress.pace(tx_abs, time.monotonic()))
                progress.told = [*progress.told[1 - KEEP:], (time.time(), tx_abs)]
                _keep(tracker, interface, stream_id, "sent_when", progress.told)
                trouble = progress.read(tx_abs, line)
                if trouble != told:
                    told = trouble
                    _tell(tracker, interface, stream_id, told)
                return
            sent_all = True     # its last count; some cards need seconds to close after that
            if tx_abs:
                _keep(tracker, interface, stream_id, "worker_rate", 0.0)
                _keep(tracker, interface, stream_id, "all_sent", True)
            LOG.debug("[dpdk] STAT: stream=%s tx_abs=%s current=%s delta=%s",
                      stream_id, tx_abs, current, delta)
            return
        line_lower = line.lower()
        if line_lower.lstrip().startswith("cause:") or any(k in line_lower for k in (
            "error", "failed", "fail", "cannot", "unable",
            "invalid", "not found", "missing",
        )):
            LOG.error("[dpdk] %s", line)
            error_lines.append(line)
        elif any(k in line_lower for k in ("warning", "warn")):
            LOG.warning("[dpdk] %s", line)
        else:
            LOG.info("[dpdk] %s", line)

    # Cache the fd once; proc.stdout's wrapper survives until
    # `proc` is GC'd at end of scope.
    stdout_fd = proc.stdout.fileno() if proc.stdout else -1
    unfinished_line = b""

    def _has_output(seconds):
        """Wait for output. With poll(): select() fails for a number above
        1023, which a server with many open files gets."""
        poller = select.poll()
        poller.register(stdout_fd, select.POLLIN)
        return bool(poller.poll(seconds * 1000))

    def _read_output():
        """Take the output that is there. After _has_output() this does not
        wait, also not for the end of a line."""
        nonlocal stdout_fd, unfinished_line
        data = os.read(stdout_fd, 65536)
        if not data:
            stdout_fd = -1      # closed: there will be no more
            data = b"\n"
        *lines, unfinished_line = (unfinished_line + data).split(b"\n")
        for line in lines:
            _process_one_line(line.decode("utf-8", "replace"))

    def _read_until_it_has_ended(seconds):
        """The last line of tx_worker has the count of all its packets. Not
        longer than some seconds: a process that it has started may keep the
        output open."""
        give_up_at = time.monotonic() + seconds
        while stdout_fd >= 0 and time.monotonic() < give_up_at:
            has_ended = proc.poll() is not None
            if _has_output(0 if has_ended else 0.1):
                _read_output()
            elif has_ended:
                break

    try:
        _POLL_TIMEOUT_S = 0.5

        while True:
            # Stop-event check FIRST so a request that came in while
            # we were blocked in the previous select returns control
            # to the caller before we attempt another read.
            if stop_event.is_set():
                LOG.debug("[dpdk] stop_event set — exiting stdout reader")
                break

            # Process-died check. If the child exited (clean or
            # crashed), the rest of its output is read below. Without
            # this the loop would spin forever calling select on a
            # closed pipe.
            if proc.poll() is not None:
                break

            if stdout_fd < 0:
                # No stdout to read — degenerate; just wait for proc
                # to exit so the poll() check above eventually fires.
                if stop_event.wait(_POLL_TIMEOUT_S):
                    break
                continue

            try:
                if _has_output(_POLL_TIMEOUT_S):
                    _read_output()
                # else 500 ms passed with no data — loop back to the
                # stop_event + poll() checks. This is the whole
                # point of the v0.3.2 refactor.
            except OSError:
                stdout_fd = -1      # closed under us — wait for its end

        # Check if process exited immediately without output (likely a failure)
        if not seen_output:
            # Wait a moment to see if process exits
            _read_until_it_has_ended(0.5)
            if proc.poll() is not None and not seen_output:
                rc = proc.returncode
                if rc != 0:
                    LOG.error("[dpdk] tx_worker exited immediately with code %d (no output captured)", rc)
                    LOG.error("[dpdk] This usually indicates:")
                    LOG.error("[dpdk]   - Missing libraries (check LD_LIBRARY_PATH)")
                    LOG.error("[dpdk]   - Permission denied (need root/sudo)")
                    LOG.error("[dpdk]   - Invalid command arguments")
                    LOG.error("[dpdk]   - Device not bound to DPDK")
                    error_lines.append(f"Process exited with code {rc} (no output)")
    except Exception as e:  # defensive
        LOG.warning("[dpdk] stdout reader error: %s", e)
        error_lines.append(f"Error reading output: {e}")
    finally:
        # Two-stage shutdown:
        #   1. SIGINT the known process group (graceful — tx_worker's
        #      handler sets keep_running=0 and the workers drain).
        #   2. If it doesn't exit in 3s, escalate to SIGKILL on the group.
        #      It gets more time when it has only the card to close: the
        #      driver of AMD needs 6 s, and is not ended in the middle of it.
        # Then sweep any orphan tx_worker for the SAME stream_id that
        # might have survived a previous launcher (e.g. server SIGKILL).
        # Without the sweep, repeated start/stop cycles would leak
        # tx_worker processes that keep blasting traffic after we're gone.
        if proc.poll() is None:
            try:
                pgid = os.getpgid(proc.pid)
            except Exception:
                pgid = None
            try:
                if pgid is not None:
                    os.killpg(pgid, signal.SIGINT)
                else:
                    proc.send_signal(signal.SIGINT)
                try:
                    _give_up_at = time.monotonic() + 3.0
                    _read_until_it_has_ended(3.0)
                    if sent_all:
                        _give_up_at += CLOSE_SECS
                        _read_until_it_has_ended(CLOSE_SECS)
                    proc.wait(timeout=max(0.0, _give_up_at - time.monotonic()))
                except subprocess.TimeoutExpired:
                    LOG.warning("[dpdk] tx_worker pid=%s did not exit on SIGINT, escalating to SIGKILL",
                                proc.pid)
                    try:
                        if pgid is not None:
                            os.killpg(pgid, signal.SIGKILL)
                        else:
                            proc.kill()
                    except Exception:
                        proc.kill()
            except Exception as e:
                LOG.warning("[dpdk] error during shutdown of pid=%s: %s", proc.pid, e)
                try:
                    proc.kill()
                except Exception:
                    pass

        try:
            _read_until_it_has_ended(1.0)       # when it ended by itself
            # Its output is closed a moment before it has ended. A killed one
            # counted as finished, and its run directory stayed.
            proc.wait(timeout=1.0)
        except Exception as e:
            LOG.debug("[dpdk] last output of stream_id=%s: %s", stream_id, e)

        # Orphan reaper: any tx_worker that's still running with our
        # stream_id is a leftover from a prior launcher we lost track of.
        # SIGTERM first (lets DPDK release hugepages cleanly), SIGKILL
        # 1s later as a backstop. Scoped by stream_id so we don't
        # disturb other concurrent streams.
        #
        # v0.5.253 (audit DPDK-1): mirror the pre-launch sweep (line
        # 480) — the previous pattern `--stream-id <sid>` had two
        # bugs. First, pkill treats a pattern that starts with `--`
        # as an unknown option and returns rc=2, so the whole reaper
        # was a silent no-op. Second, adding just `--` re-opens the
        # v0.5.119 friendly-fire regression: `--stream-id <sid>` also
        # matches the rx_worker cmdline (both binaries share it), so
        # cleaning up tx would SIGKILL the paired rx. Anchor on the
        # `tx_worker` binary name AND pass `--` before the pattern.
        try:
            sweep_pat = f"tx_worker.*--stream-id {stream_id}"
            r = subprocess.run(
                ["pkill", "-TERM", "-f", "--", sweep_pat],
                capture_output=True, timeout=3,
            )
            if r.returncode == 0:
                LOG.warning("[dpdk] reaped orphan tx_worker(s) for stream_id=%s", stream_id)
                import time as _t
                _t.sleep(1.0)
                subprocess.run(
                    ["pkill", "-KILL", "-f", "--", sweep_pat],
                    capture_output=True, timeout=3,
                )
        except Exception as e:
            LOG.debug("[dpdk] orphan-reaper for stream_id=%s: %s", stream_id, e)

        give_back_cores(stream_id)
        if proc.poll() is not None:
            remove_run_dir(file_prefix)

    rc = proc.returncode if proc.returncode is not None else 0
    
    # Check for BNXT ULP errors - return special code for automatic fallback
    is_broadcom_ulp_error = False
    if rc != 0 and error_lines and not stop_event.is_set():
        error_text = "\n".join(error_lines).lower()
        if "bnxt" in error_text and ("ulp" in error_text or "stats cache" in error_text or "timeout" in error_text or "-110" in error_text or "hwrm" in error_text):
            is_broadcom_ulp_error = True
    
    # Log final status with error details if any
    if rc != 0:
        LOG.error("[dpdk] stream '%s' (id=%s) failed with exit code %s", stream_name, stream_id, rc)
        if error_lines:
            LOG.error("[dpdk] Error details:")
            for err_line in error_lines:
                LOG.error("[dpdk]   %s", err_line)
            
            if is_broadcom_ulp_error:
                LOG.error("[dpdk] ⚠️  BNXT ULP initialization error detected")
                LOG.error("[dpdk] This is a known issue with some Broadcom NICs (vendor 14e4)")
                LOG.error("[dpdk] The error 'Failed to allocate stats cache table' indicates a firmware/driver issue.")
                LOG.error("[dpdk] Automatically falling back to Scapy backend...")
                LOG.error("[dpdk] Note: To permanently use Scapy, choose 'Send with: Scapy' in the stream")
    else:
        LOG.info("[dpdk] stream '%s' (id=%s) finished successfully, rc=%s", stream_name, stream_id, rc)
    
    if rc != 0 and not is_broadcom_ulp_error and not stop_event.is_set():
        _tell(tracker, interface, stream_id, why_it_ended("tx_worker", error_lines, rc))

    # Return special exit code 100 for Broadcom ULP errors (triggers automatic Scapy fallback)
    if is_broadcom_ulp_error:
        return 100
    
    return rc


# ------------------------- Internals -------------------------

def _uuid() -> str:
    import uuid as _uuid_mod
    return str(_uuid_mod.uuid4())

def _safe_get_tx(tracker, interface: str, stream_id: str) -> int:
    try:
        return int(tracker.get_tx_count_by_id(interface, stream_id))
    except Exception:
        return 0

_FIELD_NAMES = {"src_mac": "source MAC address", "dst_mac": "destination MAC address",
                "src_ip": "source IPv4 address", "dst_ip": "destination IPv4 address"}


def _can_wait(program: str) -> bool:
    """tx_worker has --wait. One from before an upgrade does not."""
    try:
        with open(program, "rb") as f:
            return b"READY stream=" in f.read()
    except OSError:
        return False


def _tell(tracker, interface: str, stream_id: str, text: Optional[str]) -> None:
    """Keep with the stream why it doesn't send; the statistics show it."""
    _keep(tracker, interface, stream_id, "last_error", text)


def _keep(tracker, interface: str, stream_id: str, field: str, value) -> None:
    try:
        tracker.set_stream_field(interface, stream_id, field, value)
    except Exception as e:
        LOG.debug("[dpdk] %s of stream_id=%s not kept: %s", field, stream_id, e)


class _Progress:
    """What the lines "STAT ..." of tx_worker, one each second, say about how
    it sends. ``rate``: what was asked for, or that of the link, 0 = not known.
    ``shared``: those of its cores that another DPDK program has too."""

    STUCK = 3           # so many lines without a new packet
    LOOKS = 5           # the rate is that of so many lines
    PACE = 3            # the rate to show is that of so many seconds

    def __init__(self, interface: str, rate: int, shared: set):
        self.interface, self.rate, self.shared = interface, rate, shared
        self.counts = []
        self.seen = []
        self.told = []      # see utils/at_once.py

    def pace(self, sent: int, now: float) -> Optional[float]:
        """Packets per second, None after the first line. Whoever asks from
        time to time how many were sent, finds the count of one second more or
        less, and at 100 % of the link a rate of 60 or 140 %."""
        self.seen = [*self.seen[-self.PACE:], (now, sent)]
        (began, before) = self.seen[0]
        return max(sent - before, 0) / (now - began) if now - began > 0.5 else None

    def read(self, sent: int, line: str) -> Optional[str]:
        """The text for the user, or None. Newer programs add "due=" (so many
        should have been sent by now) and "link=down" to the line."""
        if "link=down" in line:
            self.counts.clear()
            return (f"{self.interface} has no link, so the packets are lost. "
                    f"Check the cable and the other side.")
        self.counts = [*self.counts[-self.LOOKS:], sent]
        if len(self.counts) > self.STUCK and self.counts[-1 - self.STUCK] == sent:
            due = re.search(r"\bdue=(\d+)", line)
            missing = int(due[1]) - sent if due else 0
            return (f"The card of {self.interface} takes no more packets"
                    + (f": {missing:,} are missing" if missing > 0 else "")
                    + ". Check the link and the other side, then start the stream again.")
        looks = len(self.counts) - 1
        if self.shared and looks == self.LOOKS and \
                sent - self.counts[0] < 0.95 * self.rate * looks:
            cores = ", ".join(map(str, sorted(self.shared)))
            return (f"This stream sends less than was asked for. It shares processor "
                    f"cores ({cores}) with another DPDK stream: stop that one, or use "
                    f"fewer TX cores and RX queues.")
        return None


def _is_eal_error(line: str) -> bool:
    """For a line of DPDK itself. The last one before a program ends, "Error -
    exiting with code: 1", has no reason; that follows in "Cause: ..."."""
    line = line.lower()
    return "exiting with code" not in line and any(
        word in line for word in ("error", "failed", "cannot", "no free", "no available"))


def why_it_ended(program: str, lines: List[str], rc: Optional[int]) -> str:
    """Why a DPDK program ended, from what it wrote, for the user."""
    lines = [line.strip() for line in lines]
    causes = [line[len("Cause:"):].strip() for line in lines
              if line.lower().startswith("cause:")]
    said = [line for line in lines if not line.lower().startswith("cause:")
            and "exiting with code" not in line.lower()]
    text = "; ".join(causes[-1:] + said[-1:] if causes else said[-2:])[:400] \
        or f"exit code {rc}"
    everything = " ".join(lines).lower()
    hint = ""
    if any(sign in everything for sign in (
            "mbuf_pool", "mempool create", "hugepage", "hugetlbfs")):
        hint = " There are not enough free hugepages."
    elif "resource busy" in everything:         # it has "no port" then too
        hint = " Another program uses this card."
    elif any(sign in everything for sign in (
            "no dpdk port", "no ethernet port", "no dpdk-attached port")):
        hint = " The port is not ready for DPDK; use Setup DPDK."
    if rc is not None and rc < 0 and not causes:
        hint = f" {_signal_text(-rc)}{hint}"
    return f"{program} ended: {text}{'' if text[-1] in '.?!' else '.'}{hint}"


def _signal_text(number: int) -> str:
    if number == signal.SIGILL:
        return ("It was built for another processor, or the card is only "
                "emulated by a virtual machine. Build DPDK again on this server.")
    try:
        name = signal.Signals(number).name
    except ValueError:
        name = f"signal {number}"
    return f"{name} ended it."


def remove_run_dir(file_prefix: str) -> None:
    """The folder of a program that has ended. DPDK leaves it there, and each
    start has a new name."""
    if file_prefix and os.sep not in file_prefix:
        shutil.rmtree(os.path.join(DPDK_RUN_DIR, file_prefix), ignore_errors=True)


def _resolve_duration_seconds(stream_data: Dict[str, Any]) -> Optional[int]:
    # Honor tx_duration first (new style)
    txd = stream_data.get("tx_duration", {}) or {}
    if str(txd.get("mode") or "").strip().lower() == "seconds":
        try:
            return int(txd.get("seconds") or 0)
        except Exception:
            return 0

    # Fall back to stream_rate_control / legacy fields
    rc = stream_data.get("stream_rate_control", {}) or {}
    mode = rc.get("stream_duration_mode") or stream_data.get("stream_duration_mode")
    if str(mode or "").strip().lower() == "seconds":
        try:
            return int(rc.get("stream_duration_seconds", stream_data.get("stream_duration_seconds", 10)) or 10)
        except Exception:
            return 10
    return None

def _resolve_tx_worker_bin() -> str:
    """
    Search order — prefer freshly-rebuilt install-dir binaries over the wheel-
    shipped one, because the wheel's tx_worker is built against an old DPDK
    ABI (e.g. so.22) but a fresh `install_dpdk.sh` build links against the
    currently-installed DPDK (e.g. so.24). Picking the wheel binary on a box
    where DPDK was rebuilt produces:
        error while loading shared libraries: librte_ethdev.so.22:
        cannot open shared object file
    and exit code 127.

    Order:
      1) $TX_WORKER_BIN if file exists                             — explicit override
      2) /opt/netgen/resources/dpdk/tx_worker/build/tx_worker      — current install dir
      3) /opt/OSTG/resources/dpdk/tx_worker/build/tx_worker        — legacy install dir
      4) importlib.resources: resources.dpdk.tx_worker (wheel)     — likely stale ABI
      5) path relative to this file
      6) CWD fallback
      7) Legacy local tree (./tx_worker/build/tx_worker)
    """
    # 1) explicit env override
    p = os.environ.get("TX_WORKER_BIN")
    if p and os.path.exists(p):
        LOG.debug("[dpdk] TX_WORKER_BIN=%s", p)
        return os.path.abspath(p)

    # 2) /usr/local/bin/tx_worker — operator-bite caught on srv06
    # (Jun 11 2026): install_dpdk.sh Step 6 `make install` lands the
    # rebuilt binary here, the v0.5.67 health probe checks here,
    # AND it's the first thing on $PATH. But the launcher's search
    # order skipped it, so /api/dpdk/status reported tx_worker_exists
    # while the stream launch said "binary not found". Promoted to
    # priority 2 so install_dpdk.sh's authoritative copy wins over
    # the wheel-shipped stale-ABI fallback.
    cand = "/usr/local/bin/tx_worker"
    if os.path.exists(cand):
        LOG.debug("[dpdk] using /usr/local/bin/tx_worker (install_dpdk.sh)")
        return cand

    # 3-4) install-dir binaries (rebuilt by install_dpdk.sh against current DPDK)
    for install_dir in ("/opt/netgen", "/opt/OSTG"):
        cand = os.path.join(install_dir, "resources", "dpdk", "tx_worker", "build", "tx_worker")
        if os.path.exists(cand):
            LOG.debug("[dpdk] using install-dir tx_worker: %s", cand)
            return os.path.abspath(cand)

    # 4) packaged resource (wheel-shipped — fallback only; ABI may be stale)
    try:
        # Python 3.9+: importlib.resources.files
        try:
            from importlib.resources import files as _res_files
            pkg = "resources.dpdk.tx_worker"
            rp = _res_files(pkg) / "build" / "tx_worker"
            if rp and os.path.exists(rp.as_posix()):
                LOG.debug("[dpdk] falling back to wheel tx_worker: %s (may have stale DPDK ABI)", rp.as_posix())
                return os.path.abspath(rp.as_posix())
        except Exception:
            # Back-compat: importlib.resources.path
            from importlib import resources as _res
            with _res.path("resources.dpdk.tx_worker", "build") as _build_dir:
                cand = os.path.join(str(_build_dir), "tx_worker")
                if os.path.exists(cand):
                    return os.path.abspath(cand)
    except Exception as e:
        LOG.debug("[dpdk] importlib.resources lookup failed: %s", e)

    # 5) relative to this file (site-packages layout has ../resources/…)
    here = os.path.dirname(__file__)
    cand = os.path.abspath(os.path.join(here, "..", "resources", "dpdk", "tx_worker", "build", "tx_worker"))
    if os.path.exists(cand):
        return cand

    # 6) cwd fallback
    cand = os.path.abspath(os.path.join(os.getcwd(), "resources", "dpdk", "tx_worker", "build", "tx_worker"))
    if os.path.exists(cand):
        return cand

    # 7) legacy local tree
    cand = os.path.abspath(os.path.join(os.getcwd(), "tx_worker", "build", "tx_worker"))
    if os.path.exists(cand):
        return cand

    # give a helpful path anyway
    return os.path.abspath(os.path.join(os.getcwd(), "resources", "dpdk", "tx_worker", "build", "tx_worker"))

def _read_json(path: str):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _cards_named(iface: str) -> list:
    """[(address, note)] of the cards that had this name when they were bound.
    One that DPDK has now comes first."""
    notes = []
    for path in BIND_HISTORIES:
        history = _read_json(path)
        if isinstance(history, dict):
            notes += history.items()
    saved = _read_json(BIND_REGISTRY)
    if isinstance(saved, dict):
        notes += [(note.get("pci"), {**note, "name": note.get("iface_name")})
                  for note in saved.get("binds") or [] if isinstance(note, dict)]
    iface = str(iface or "").strip()
    found = [(bdf, note) for bdf, note in notes
             if bdf and iface and isinstance(note, dict)
             and str(note.get("name") or "").strip() == iface]
    from utils.dpdk_bind_safety import held_by_dpdk
    return sorted(found, key=lambda card: not held_by_dpdk(card[0]))


def _iface_to_bdf(iface: str) -> Optional[str]:
    """Turn 'enp13s0f0np0' into '0000:0d:00.0': as Linux has it, else as noted
    when the card was bound to DPDK, by the admin page or by the client."""
    from utils.nic_counters import iface_to_pci_bdf
    try:
        bdf = iface_to_pci_bdf(iface)
        if bdf:
            return bdf
    except Exception:
        pass
    return next((bdf for bdf, _note in _cards_named(iface)), None)


def _pci_vendor(bdf: str) -> str:
    from utils import dpdk_bind_safety
    try:
        with open(f"{dpdk_bind_safety.SYS_PCI}/{bdf}/vendor") as f:
            return f.read().strip().lower()
    except OSError:
        return ""


def card_of_dpdk(interface: str) -> Optional[str]:
    """The address of the card of this port if DPDK holds it, else None."""
    from utils.dpdk_bind_safety import held_by_dpdk
    bdf = _iface_to_bdf(interface)
    return bdf if bdf and held_by_dpdk(bdf) else None


def other_user_of(bdf: str, stream_id: str, rows) -> Optional[str]:
    """What another stream does with a card that DPDK holds, or None. Only one
    program can use such a card. ``rows``: the streams that run; "card" is the
    one that they send from, see card_of_dpdk()."""
    from utils.dpdk_bind_safety import held_by_dpdk
    from utils.dpdk_rx_manager import registry
    if not held_by_dpdk(bdf):
        return None
    rows = [row for row in list(rows) if row.get("stream_id") != stream_id]
    for row in rows:
        if row.get("card") == bdf:
            return f"sends the stream '{row.get('stream_name')}'"
    for receives in registry().on_card(bdf):
        if receives != stream_id:
            names = [row.get("stream_name") for row in rows
                     if row.get("stream_id") == receives]
            return f"receives the stream '{(names or [receives])[0]}'"
    return None


def in_use(interface: str, user: str) -> str:
    """The text for a port with other_user_of()."""
    return (f"{interface} is in use: it {user}. A card that is bound to DPDK "
            f"can do one thing at a time. Stop that stream first")


def _reset_card(bdf: str) -> None:
    from utils import dpdk_bind_safety
    path = f"{dpdk_bind_safety.SYS_PCI}/{bdf}/reset"
    if not (dpdk_bind_safety.held_by_dpdk(bdf) and os.path.exists(path)):
        return
    try:
        with open(path, "w") as f:
            f.write("1")
        time.sleep(0.5)
    except OSError as e:
        LOG.debug("[dpdk] reset of %s failed: %s", bdf, e)


def _bdf_numa_node(bdf: str) -> int:
    try:
        p = f"/sys/bus/pci/devices/{bdf}/numa_node"
        if os.path.exists(p):
            v = int(open(p).read().strip())
            return v if v >= 0 else 0
    except Exception:
        pass
    return 0

# A DPDK program keeps its cores fully busy: two on one core lose packets.
# {stream id: cores of its tx_worker}, and {"rx <stream id>": cores} while an
# rx_worker starts. Those that run are in the registry of dpdk_rx_manager.
_taken_cores: Dict[str, set] = {}
_taken_cores_lock = threading.RLock()       # the receiver asks for them while it picks
ONLINE_CORES = "/sys/devices/system/cpu/online"


def online_cores() -> list:
    """All processor cores of this computer, or none when it can't say it."""
    try:
        with open(ONLINE_CORES) as f:
            return sorted(parse_cores(f.read()))
    except OSError:
        return []


def parse_cores(corelist: str) -> set:
    """The cores in a list for EAL -l, like "2,4-6"."""
    cores = set()
    for part in str(corelist or "").split(","):
        first, _, last = part.strip().partition("-")
        if first.isdigit():
            cores.update(range(int(first), int(last if last.isdigit() else first) + 1))
    return cores


def cores_of_senders() -> set:
    """The cores of all tx_workers that run now, and of what starts."""
    with _taken_cores_lock:
        return set().union(*_taken_cores.values())


def take_cores(owner: str, pick) -> "tuple[str, set]":
    """(cores for a DPDK program as a list for EAL -l, those of them that
    another one has too). ``pick(taken)`` chooses them; nobody else can take
    one meanwhile. ``owner``: see _taken_cores."""
    from utils.dpdk_rx_manager import cores_of_receivers
    with _taken_cores_lock:
        _taken_cores.pop(owner, None)
        taken = set().union(cores_of_receivers(), *_taken_cores.values())
        corelist = pick(taken)
        cores = parse_cores(corelist)
        _taken_cores[owner] = cores
    return corelist, cores & taken


def give_back_cores(owner: str) -> None:
    with _taken_cores_lock:
        _taken_cores.pop(owner, None)


def cores_in_order(near: list, others: list, taken: set) -> list:
    """The best ones first: free ones next to the card, other free ones, and
    only then those that another DPDK program has."""
    return sorted([*near, *others], key=lambda cpu: cpu in taken)


def _pick_corelist_on_node(numa_node: int, count: int = 2,
                           taken: Optional[set] = None,
                           may_be_fewer: bool = False) -> str:
    """
    Pick `count` distinct CPUs on the requested NUMA node, comma-joined for EAL -l.
    Falls back to a sensible default ('0,2,4,6,...' truncated to count) if lscpu fails.
    CPUs of other nodes come next, and those in `taken` last. With `may_be_fewer`
    (netgen chose the count) none of those is used while two others are free.

    One of them is the EAL main lcore; the remaining (count - 1) become
    tx_worker worker lcores driving N TX queues.
    """
    if count < 2:
        count = 2
    taken = taken or set()
    try:
        out = subprocess.check_output(["lscpu", "-e=CPU,NODE"], text=True)
        near, others = [], []
        for line in out.strip().splitlines()[1:]:
            parts = line.split()
            if len(parts) != 2 or not parts[1].isdigit():
                continue        # "-": this core is off
            cpu, node = parts
            (near if node == str(numa_node) else others).append(int(cpu))
        cores = cores_in_order(near, others, taken)
        free = len([cpu for cpu in cores if cpu not in taken])
        if may_be_fewer:
            count = min(count, max(2, free))
        if free < count and taken:
            LOG.warning("[dpdk] too few free cores for %d; some are shared with "
                        "another DPDK stream", count)
        if len(cores) >= 2:
            # Fewer than asked when there are no more.
            return ",".join(str(c) for c in cores[:count])
    except Exception:
        pass
    # Generic even-numbered fallback (avoids HT siblings on most x86 layouts)
    return ",".join(str(2 * i) for i in range(count))

def _first_from(*pairs, default=None):
    for d, key in pairs:
        if isinstance(d, dict) and key in d and d[key] not in (None, ""):
            return d[key]
    return default

def _resolve_l2_l3_l4(stream_data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Extract MACs, IPs, UDP ports, VLAN, frame size from stream_data.
    Prefers protocol_data.* with fallbacks to top-level.
    """
    pd = stream_data.get("protocol_data", {}) or {}
    mac_pd = pd.get("mac", {}) or {}
    ipv4_pd = pd.get("ipv4", {}) or {}
    udp_pd = pd.get("udp", {}) or {}
    vlan_pd = pd.get("vlan", {}) or {}

    src_mac = _first_from((mac_pd, "mac_source_address"),
                          (stream_data, "mac_source_address"),
                          (stream_data, "mac_src"), (stream_data, "mac_source"))
    dst_mac = _first_from((mac_pd, "mac_destination_address"),
                          (stream_data, "mac_destination_address"),
                          (stream_data, "mac_dst"), (stream_data, "mac_destination"))

    src_ip = _first_from((ipv4_pd, "ipv4_source"), (stream_data, "src_ip"))
    dst_ip = _first_from((ipv4_pd, "ipv4_destination"), (stream_data, "dst_ip"))

    def _pick_port(*vals, default=None):
        for v in vals:
            if v is None:
                continue
            s = str(v).strip()
            if s == "":
                continue
            try:
                x = int(s, 10)
                if 0 < x < 65536:
                    return x
            except Exception:
                pass
        return default

    # Not 4791: a card with RDMA keeps those packets to itself, and the whole
    # stream looked lost.
    udp_sport = _pick_port(udp_pd.get("udp_source_port"),
                           stream_data.get("udp_source_port"),
                           stream_data.get("udp_sport"),
                           default=udp_ports.SOURCE)
    udp_dport = _pick_port(udp_pd.get("udp_destination_port"),
                           stream_data.get("udp_destination_port"),
                           stream_data.get("udp_dport"),
                           default=udp_ports.DESTINATION)

    # v0.5.124: use the shared resolver. Originally inlined in
    # v0.5.120/121; v0.5.124 hoists to utils/vlan_helpers so the
    # exact same logic governs every TX-side packet builder
    # (generic, uec, rocev2, dpdk_tx_worker). One reviewable
    # source of truth makes the bug shape structurally impossible
    # — see the saga summary in the v0.5.123 CHANGELOG.
    from utils.vlan_helpers import resolve_tx_vlan_id
    vlan_id = resolve_tx_vlan_id(stream_data)

    # v0.5.253 (audit DPDK-8): fall back to protocol_selection.frame_size
    # for parity with _resolve_target_pps and resolve_actual_tx_cores.
    # Pre-fix, a stream whose dialog stored frame size only under
    # protocol_selection got `--size 64` on the wire while the pps math
    # (and auto-tx-cores calc) used the real size — same class of bug
    # as v0.5.121 (VLAN under protocol_selection).
    frame_size = _frame_size(stream_data)

    return dict(
        src_mac=src_mac, dst_mac=dst_mac,
        src_ip=src_ip,   dst_ip=dst_ip,
        udp_sport=udp_sport, udp_dport=udp_dport,
        vlan_id=vlan_id, frame_size=frame_size,
    )

def _frame_size(stream_data: Dict[str, Any]) -> int:
    ps = stream_data.get("protocol_selection") or {}
    for value in (stream_data.get("frame_size"), ps.get("frame_size")):
        try:
            return int(value)
        except (TypeError, ValueError):
            pass
    return 64


def _size_for_worker(stream_data: Dict[str, Any], frame_size: int,
                     vlan_id: Optional[int]) -> int:
    """The size of a stream is that on the wire. The card adds the last 4 bytes,
    the checksum (FCS), to what tx_worker gives it."""
    smallest = 60
    if vlan_id is not None and wants_timestamps(stream_data):
        smallest = 14 + 4 + 20 + 8 + 16     # its time needs 16 bytes after UDP
    return max(frame_size - 4, smallest)


def wants_timestamps(stream_data: Dict[str, Any]) -> bool:
    return bool(stream_data.get("enable_timestamps") or stream_data.get("latency_enabled")
                or (stream_data.get("protocol_selection") or {}).get("enable_timestamps"))


MOST_BYTES = 16000 + 4      # MAX_FRAME in tx_worker.c and the checksum


def wrong_value(stream_data: Dict[str, Any]) -> Optional[str]:
    """Which value of a stream DPDK can't send, for the user, or None.
    tx_worker would end, or something else would be sent instead of it."""
    from utils.vlan_helpers import _TAGGABLE_MODES
    parts = stream_data.get("protocol_data")
    parts = {name: part for name, part in parts.items() if isinstance(part, dict)} \
        if isinstance(parts, dict) else {}
    fields = _resolve_l2_l3_l4({**stream_data, "protocol_data": parts})
    missing = [name for key, name in _FIELD_NAMES.items() if not fields.get(key)]
    if missing:
        return "The stream has no " + " and no ".join(missing)
    for key, name in _FIELD_NAMES.items():
        value = str(fields[key])
        try:
            if key.endswith("ip"):
                ipaddress.IPv4Address(value)
            elif not re.fullmatch(r"([0-9A-Fa-f]{1,2}:){5}[0-9A-Fa-f]{1,2}", value):
                raise ValueError
        except ValueError:
            return f"The {name} '{value}' is not valid"

    def out_of_range(value, most):
        text = str("" if value is None else value).strip()
        return text and not (text.isascii() and text.isdigit() and int(text) <= most)

    udp = parts.get("udp", {})
    for name, *values in (
            ("source", udp.get("udp_source_port"), stream_data.get("udp_source_port"),
             stream_data.get("udp_sport")),
            ("destination", udp.get("udp_destination_port"),
             stream_data.get("udp_destination_port"), stream_data.get("udp_dport"))):
        value = next((value for value in values if value not in (None, "")), None)
        if out_of_range(value, 65535):
            return (f"The UDP {name} port '{value}' can't be used. "
                    f"Enter a number from 1 to 65535")
    chosen = stream_data.get("protocol_selection") or {}
    mode = str(chosen.get("VLAN") or stream_data.get("VLAN") or "").strip().lower()
    vlan = _first_from((parts.get("vlan", {}), "vlan_id"), (stream_data, "vlan_id"))
    if mode in ("", *_TAGGABLE_MODES) and out_of_range(vlan, 4094):
        return f"The VLAN ID '{vlan}' can't be used. Enter a number from 1 to 4094"
    if _frame_size(stream_data) > MOST_BYTES:
        return (f"The frame size {_frame_size(stream_data):,} is too long. DPDK sends "
                f"up to {MOST_BYTES:,} bytes")
    return _wrong_cores(str(stream_data.get("dpdk_corelist") or "").strip())


def _wrong_cores(corelist: str) -> Optional[str]:
    if not corelist:
        return None
    if not re.fullmatch(r"\d+(-\d+)?(\s*,\s*\d+(-\d+)?)*", corelist) or \
            len(parse_cores(corelist)) < 2:
        return (f"The core list '{corelist}' can't be used. Enter two or more cores, "
                f"like 2-5 or 2,4,6")
    online = online_cores()
    without = sorted(parse_cores(corelist) - set(online)) if online else []
    return (f"The core list '{corelist}' can't be used: this server has no core "
            f"{', '.join(map(str, without))}") if without else None


def sends_long_frames() -> bool:
    """Whether the installed tx_worker can send frames that don't fit into one
    buffer. Such a program has to tell the card about them, and the name of
    that function is in the file."""
    try:
        return _file_has(_resolve_tx_worker_bin(), "rte_eth_dev_set_mtu")
    except Exception:       # there may be no program at all
        return False


def _file_has(path: str, text: str) -> bool:
    """Whether a program has this text in it."""
    found = os.stat(path)
    return _search(path, (found.st_mtime_ns, found.st_size), text)


@functools.lru_cache(maxsize=32)
def _search(path: str, _version, text: str) -> bool:
    with open(path, "rb") as f:
        return text.encode() in f.read()


# A text that only the DPDK programs of this version of netgen write.
_NEW_IN_TX_WORKER, _NEW_IN_RX_WORKER = " due=", "] link=up"


def old_programs() -> List[str]:
    """The installed DPDK programs that are older than this netgen. An upgrade
    of netgen leaves them as they are: they are built on the server."""
    from utils.dpdk_rx_worker import _resolve_rx_worker_bin
    old = []
    for name, find, new in (("tx_worker", _resolve_tx_worker_bin, _NEW_IN_TX_WORKER),
                            ("rx_worker", _resolve_rx_worker_bin, _NEW_IN_RX_WORKER)):
        try:
            if not _file_has(find(), new):
                old.append(name)
        except Exception:       # it is not there: that is told elsewhere
            pass
    return old


def _user_specified_tx_cores(stream_data: Dict[str, Any]) -> bool:
    """Return True iff the stream JSON has an explicit dpdk_tx_cores
    setting from the user (anywhere we look). Used to distinguish "user
    really wants single-queue" from "user didn't touch the field" so we
    can auto-bump tx_cores for Line Rate streams without overriding an
    explicit choice."""
    if not isinstance(stream_data, dict):
        return False
    if stream_data.get("dpdk_tx_cores") not in (None, ""):
        return True
    ps = stream_data.get("protocol_selection") or {}
    if isinstance(ps, dict) and ps.get("dpdk_tx_cores") not in (None, ""):
        return True
    if os.environ.get("DPDK_TX_CORES"):
        return True
    return False


def _auto_tx_cores_for_line_rate(interface: str, frame_size: int) -> int:
    """Pick a tx_cores value sufficient to saturate the interface's link
    speed at the given frame size. Returns 1 if the link speed can't be read."""
    try:
        if not interface:
            return 1
        link_mbps = _read_link_speed_mbps(interface)
        if link_mbps <= 0:
            return 1
        # L1 bytes per frame = frame_size + 20 (preamble + IFG)
        line_pps = max(1, (link_mbps * 1_000_000) // ((max(60, int(frame_size)) + 20) * 8))
        return cores_for(line_pps, frame_size)
    except Exception:
        return 1


def _resolve_tx_cores(stream_data: Dict[str, Any]) -> int:
    """
    Number of TX worker threads (= TX queues) inside the tx_worker process.

    Default 1 (single queue, backwards-compatible). Higher values let a single
    NIC port saturate higher line rates by spreading TX across multiple queues
    and lcores.

    Reads (in order):
      stream_data['dpdk_tx_cores']
      stream_data['protocol_selection']['dpdk_tx_cores']
      env DPDK_TX_CORES
    """
    candidates = []
    candidates.append(stream_data.get("dpdk_tx_cores"))
    ps = stream_data.get("protocol_selection", {}) or {}
    candidates.append(ps.get("dpdk_tx_cores"))
    candidates.append(os.environ.get("DPDK_TX_CORES"))
    for v in candidates:
        if v in (None, ""):
            continue
        try:
            n = int(v)
            if n >= 1:
                return min(n, 32)  # MAX_TX_WORKERS in tx_worker.c
        except Exception:
            pass
    return 1


def _resolve_count_flags(stream_data: Dict[str, Any]) -> list:
    """v0.5.128: build the --src/dst-{ip,port}-count cmd flags from
    a stream's config. Look in both top-level (API-direct convention)
    and protocol_data.{ipv4,udp} (dialog convention). Top-level wins
    when set explicitly; otherwise the dialog's nested value applies.

    Pre-v0.5.128 only the top-level short form was read, so dialog-
    driven streams that set dst_port_count=64 (via
    protocol_data.udp.udp_destination_port_count) got no flag → TX
    cycled nothing → RSS landed every packet on queue 0 →
    multi-queue rx_worker provided no benefit.

    Returns a flat list ready to extend the tx_worker argv.
    """
    pd = stream_data.get("protocol_data") or {}
    udp = pd.get("udp") or {}
    ipv4 = pd.get("ipv4") or {}

    def counts(section, on, count):
        """0 when the tick or the mode is off, as in the window and for Scapy.
        A stream without one counts."""
        return 0 if section.get(on, True) in (False, None, "Fixed") else section.get(count)
    pairs = (
        ("--src-ip-count",
         stream_data.get("src_ip_count"),
         counts(ipv4, "ipv4_source_mode", "ipv4_source_increment_count")),
        ("--dst-ip-count",
         stream_data.get("dst_ip_count"),
         counts(ipv4, "ipv4_destination_mode", "ipv4_destination_increment_count")),
        ("--src-port-count",
         stream_data.get("src_port_count"),
         counts(udp, "udp_increment_source_port", "udp_source_port_count")),
        ("--dst-port-count",
         stream_data.get("dst_port_count"),
         counts(udp, "udp_increment_destination_port", "udp_destination_port_count")),
    )
    out = []
    for cli_flag, top_val, pd_val in pairs:
        # Top-level wins when set; fall through to protocol_data.
        chosen = top_val if top_val not in (None, "") else pd_val
        try:
            n = int(chosen or 0)
        except (TypeError, ValueError):
            n = 0
        if n >= 2:
            out += [cli_flag, str(n)]
    return out


def _resolve_target_pps(stream_data: Dict[str, Any],
                        iface: Optional[str] = None,
                        frame_size: Optional[int] = None) -> int:
    """
    Convert your rate selection into a numeric PPS for tx_worker. Only
    "Line Rate" gives 0, which is as fast as the card can. Raises ValueError,
    with a text for the user, for a rate that can't be used.
    Supports:
      - Packets Per Second (PPS)
      - Bit Rate (bps/Mbps)
      - Load (%)
      - "Line Rate" => 0
      Reads from stream_rate_control, top-level fields, protocol_selection, and tx_rate.

    v0.5.253 (audit DPDK-2): accepts an optional ``iface`` + ``frame_size``.
    Load (%) mode multiplies against the interface's actual line-rate PPS
    when ``iface`` is provided; without it (legacy callers) it falls back
    to the historical 1 GbE baseline (1.25 Mpps at 100%). Pre-fix, Load=50
    on a 100 G NIC returned 625 kpps — ~120x low — with no warning.
    """
    rc = stream_data.get("stream_rate_control", {}) or {}
    ps = stream_data.get("protocol_selection", {}) or {}
    tr = stream_data.get("tx_rate", {}) or {}

    def rate(name, key, short):
        """The value of the field, as a number above 0."""
        value = next((v for v in (rc.get(key), stream_data.get(key), ps.get(key),
                                  tr.get(short))
                      if v is not None and str(v).strip()), None)
        if value is None:
            raise ValueError(f"The stream has no {name}. Enter a number above 0.")
        try:
            number = float(str(value).strip())
        except ValueError:
            number = 0
        if not (number > 0 and math.isfinite(number)):
            raise ValueError(f"{name} '{value}' can't be used. "
                             f"Enter a number above 0.")
        return number

    def pps_for(bits_per_second):
        return at_least_one(bits_per_second / ((_frame_size(stream_data) + 20) * 8))

    def at_least_one(pps):
        return max(1, round(pps))       # 0 would be line rate

    rtype = (rc.get("stream_rate_type")
             or stream_data.get("stream_rate_type")
             or ps.get("stream_rate_type")
             or tr.get("mode")
             or "Packets Per Second (PPS)")
    rtype_l = str(rtype).strip().lower()

    if rtype_l in ("line rate", "line-rate", "linerate", "line"):
        return 0  # flood (worker decides)

    if rtype_l in ("packets per second (pps)", "pps"):
        return at_least_one(rate("PPS", "stream_pps_rate", "pps"))

    if rtype_l in ("bit rate", "bit rate (mbps)", "mbps", "bitrate"):
        return pps_for(rate("Bit Rate", "stream_bit_rate", "mbps") * 1_000_000)

    if rtype_l in ("bit rate (bps)", "bps"):
        return pps_for(rate("Bit Rate", "stream_bit_rate", "bps"))

    if rtype_l in ("load (%)", "load", "percent"):
        load = rate("Load (%)", "stream_load_percentage", "percent")
        if not iface:
            return at_least_one(1_250_000 * load / 100)
        # v0.5.253 (audit DPDK-2): scale off the interface's actual
        # line-rate PPS. Only callers that omit `iface` (legacy: unit
        # tests, hand-rolled callers) get the old 1 GbE baseline.
        fs = int(frame_size) if (frame_size and frame_size > 0) else 64
        line_pps = _compute_line_pps(iface, fs)
        if not line_pps:
            raise ValueError(
                f"Load (%) can't be used on {iface}: netgen doesn't know the "
                f"speed of its link. Use PPS or Bit Rate, or bind the card again "
                f"while its port is up.")
        return at_least_one(line_pps * load / 100)

    raise ValueError(f"The rate type '{rtype}' is not known.")


def _file_prefix(stream_id: str, iface: str) -> str:
    """
    Produce a unique, sanitized EAL file-prefix for each worker to avoid
    collisions in hugepage-backed shared mem regions across processes.
    """
    import time, re, os
    try:
        import uuid as _uuid_mod
        short = str(_uuid_mod.UUID(str(stream_id))).split("-")[0]
    except Exception:
        short = re.sub(r"[^a-zA-Z0-9]+", "", str(stream_id))[:8] or "x"
    ifx = re.sub(r"[^A-Za-z0-9_]+", "_", str(iface))
    return f"txw_{short}_{ifx}_{os.getpid()}_{int(time.time()*1000)}"

def _read_link_speed_mbps(iface: str) -> int:
    """In Mbit/s, or 0 when nobody knows it. Linux can't say it for a card that
    DPDK has; then it is the one from before the card was bound."""
    from utils import dpdk_bind_safety
    try:
        with open(f"{dpdk_bind_safety.SYS_NET}/{iface}/speed") as f:
            speeds = [f.read()]
    except OSError:
        speeds = [note.get("speed_mbps") for _bdf, note in _cards_named(iface)]
    for speed in speeds:
        try:
            if int(speed) > 0:
                return int(speed)
        except (TypeError, ValueError):
            pass
    return 0


def _compute_line_pps(iface: str, frame_size_bytes: int) -> int:
    """0 when the speed of the link is not known."""
    speed = _read_link_speed_mbps(iface)  # e.g., 100000 for 100G
    if speed <= 0:
        return 0
    l1_bytes = max(64, int(frame_size_bytes)) + 20  # preamble+IFG approx
    return max(1, int((speed * 1_000_000) // (l1_bytes * 8)))
