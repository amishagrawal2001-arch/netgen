"""RDMA stream engine shim — v0.3.12.

Bridges the per-stream "engine = rdma" path (from widgets/stream_dialog
.py engine_combo) into utils/rdma_perf.start_perftest. The streams
tab can now host RDMA streams: each one is a single perftest client
invocation running for `duration` seconds against a peer address.

Stats flow:
  * start_rdma_stream() registers a stub entry in the stream tracker
    so the Streams tab's row immediately reflects "running".
  * A background thread waits for the end of the perftest job. perftest
    says how many messages it sent, how fast, or why it failed only then:
    that goes into the tracker row, and the row is removed.

This is intentionally THIN — the real perftest lifecycle lives in
utils/rdma_perf. This shim is just glue: stream-shape ↔ start_perftest
args, plus tracker-update plumbing.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
import threading
from concurrent.futures import Future
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("rdma_stream_engine")

# How often to look whether a test has ended.
_POLL_SECS = 2.0

# How long Start watches whether a test ends at once. Not longer: the user's
# window waits 10 s for the start of all streams. When it ends later, the
# statistics say why.
_START_SECS = 0.5


def should_use_rdma(stream_data: Dict[str, Any]) -> bool:
    """True if this stream is configured for the RDMA engine."""
    if not isinstance(stream_data, dict):
        return False
    engine = str(stream_data.get("engine") or "").strip().lower()
    if engine == "rdma":
        return True
    ps = stream_data.get("protocol_selection") or {}
    if isinstance(ps, dict):
        if str(ps.get("engine") or "").strip().lower() == "rdma":
            return True
    return False


def _peer_of(rdma: Dict[str, Any]) -> Tuple[str, Any]:
    """Address and port of the server half. The port can also stand behind the
    address: 192.0.2.2:19000 or [2001:db8::2]:19000."""
    peer, port = split_peer(rdma.get("peer_addr"))
    return peer, port or rdma.get("listen_port") or rdma.get("peer_port")


def split_peer(peer: str) -> Tuple[str, str]:
    """(address, port) of 192.0.2.2:19000 or [2001:db8::2]:19000. The port is
    "" when there is none."""
    peer = str(peer or "").strip()
    parts = re.fullmatch(r"\[(.+)\](?::(\d+))?|([^:]+):(\d+)", peer)
    return (parts[1] or parts[3], parts[2] or parts[4] or "") if parts else (peer, "")


def device_of(interface: str) -> Tuple[Optional[str], int]:
    """The RDMA device of a network card and its port there, (None, 1) when it
    has none."""
    from utils.rdma_perf import _device_names, _gid_table, _list_net_ifaces, _port_numbers
    for device in _device_names():
        for port in _port_numbers(device):
            if any(row["ndev"] == interface for row in _gid_table(device, port)):
                return device, port
        if interface in _list_net_ifaces(device):
            return device, 1
    return None, 1


def _gid_index_of(device: Optional[str], port: int, peer: str) -> int:
    """The index for a stream that names none: that of the address from which
    this server reaches the peer, else the usual one of the card."""
    from utils.rdma_perf import _gid_table
    from utils.rdma_results import best_gid, gid_rows
    own = ""
    try:
        family = socket.AF_INET6 if ipaddress.ip_address(peer).version == 6 else socket.AF_INET
        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.connect((peer, 9))     # nothing is sent
            own = sock.getsockname()[0]
    except (OSError, ValueError):
        pass
    found = best_gid(gid_rows(_gid_table(device, port)), wanted=own) if device else None
    return -1 if found is None else found       # -1: perftest looks for one


def rdma_compatibility_check(stream_data: Dict[str, Any],
                             interface: str = "") -> Optional[str]:
    """None when OK, otherwise a short operator-readable reason."""
    if not isinstance(stream_data, dict):
        return "stream_data not a dict"
    rdma = stream_data.get("rdma") or {}
    if not isinstance(rdma, dict):
        return "missing rdma config block"
    peer, port = _peer_of(rdma)
    if not peer:
        return ("RDMA stream requires rdma.peer_addr, the address where the "
                "perftest server runs")
    test = (rdma.get("test") or "send_bw").strip()
    valid_tests = {"send_bw", "write_bw", "read_bw",
                   "send_lat", "write_lat", "read_lat"}
    if test not in valid_tests:
        return f"rdma.test must be one of {sorted(valid_tests)}; got {test!r}"
    if not port:
        return ("An RDMA stream needs the port on which the perftest server of "
                f"its peer waits. Write it behind the address, like {peer}:19000.")
    from utils.rdma_perf import _device_names, why_not_start
    if interface and not rdma.get("device") and _device_names() and not device_of(interface)[0]:
        return (f"{interface} is not the card of an RDMA device. Choose another TX "
                "port, or enter the device on the tab Engine.")
    return why_not_start("client", test, _opts_from_stream(stream_data, interface))


def peer_command(rdma: Dict[str, Any]) -> str:
    """What must wait on the peer for this stream. perftest wants the same test
    on both ends."""
    from utils.rdma_perf import _SUPPORTED_TESTS, _build_perftest_cmd, _is_ipv6
    test = rdma.get("test") or "send_bw"
    opts = _opts_from_stream({"rdma": {**rdma, "device": "its", "gid_index": 0}})
    opts.update(device=None, gid_index=None, ipv6=_is_ipv6(opts["peer_addr"]))
    words = _build_perftest_cmd(
        _SUPPORTED_TESTS[test], "server", test, opts["listen_port"], opts)
    at = words.index("-i")      # the port of a card with one port
    return " ".join(words[:at] + words[at + 2:])


def _name_of(stream_data: Dict[str, Any]) -> str:
    return str(stream_data.get("stream_name") or stream_data.get("name")
               or stream_data.get("stream_id") or "rdma")


def _opts_from_stream(stream_data: Dict[str, Any], interface: str = "") -> Dict[str, Any]:
    """Translate stream_data['rdma'] into start_perftest opts. A stream that
    names no device uses that of its TX port."""
    rdma = stream_data.get("rdma") or {}
    peer, port = _peer_of(rdma)
    device, ib_port = rdma.get("device"), rdma.get("ib_port") or 1
    if not device:
        device, ib_port = device_of(interface)
    gid_index = rdma.get("gid_index")
    if gid_index == -1:
        gid_index = _gid_index_of(device, ib_port, peer)
    opts: Dict[str, Any] = {
        "peer_addr": peer,
        "listen_port": port,
        "device":    device,
        "ib_port":   ib_port,
        "msg_size":  rdma.get("msg_size") or 65536,
        "qp_count":  rdma.get("qp_count") or 1,
        "duration":  rdma.get("duration") or 30,
        "gid_index": 3 if gid_index is None else gid_index,
        "bidirectional": bool(rdma.get("bidirectional")),
        "report_gbits": True,
        "stream_id": stream_data.get("stream_id"),
        "note": f"stream {_name_of(stream_data)}",
    }
    for name in ("mtu", "tx_depth"):
        if rdma.get(name) is not None:
            opts[name] = rdma[name]
    return opts


def register_perftest_with_tracker(
    *,
    tracker,
    stream_id: str,
    job_id: str,
    interface: str,
    stream_name: str,
    test: str,
    msg_size: int,
    stop_event: threading.Event,
    peer_addr: Optional[str] = None,
    rx_interface: Optional[str] = None,
    note: Optional[str] = None,
) -> None:
    """v0.5.141: shared helper that registers a perftest job in
    stream_tracker AND spawns a poll thread that mirrors its stats
    into the tracker.

    Used by:
      * `start_rdma_stream` (per-stream `engine=rdma` path) — registers
        on stream creation.
      * `/api/rdma/perftest/start` for client-role jobs (Blast RDMA
        Flow + Topology Test dialogs) — pre-v0.5.141 those jobs only
        appeared in `/api/rdma/perftest/jobs`; the unified Streams
        Stats panel never saw them.

    Tracker entry shape mirrors the DPDK / Scapy launch paths. tx_count
    counts messages, and frame_size is the size of one.
    """
    from utils.rdma_perf import get_perftest_job, stop_perftest

    row = None
    future = Future()       # Stop and Restart wait for the end with this
    future.set_running_or_notify_cancel()
    try:
        if hasattr(tracker, "add_stream"):
            display_name = (
                stream_name
                or note
                or f"rdma-{test}-{job_id[:8]}"
            )
            tracker.add_stream({
                "stream_id":   stream_id,
                "interface":   interface,
                "stream_name": display_name,
                "stop_event":  stop_event,
                "rx_thread":   None,
                "rx_interface": rx_interface or interface,
                # perftest does its own RX counting internally;
                # flow tracking is meaningless here.
                "flow_tracking_enabled": False,
                "frame_size":  int(msg_size or 65536),
                "future":      future,
                # v0.5.141: stash the perftest test variant so the
                # stream-stats Engine column can render "RDMA Send"
                # etc. (it already reads stream.rdma.test).
                "rdma": {
                    "test": test,
                    "peer_addr": peer_addr,
                    "msg_size": int(msg_size or 65536),
                    "job_id": job_id,
                },
                "engine": "rdma",
            })
        if hasattr(tracker, "find_stream_by_id"):
            row = tracker.find_stream_by_id(interface, stream_id)
        if hasattr(tracker, "mark_runtime_engine"):
            tracker.mark_runtime_engine(
                interface, stream_id, runtime_engine="rdma",
            )
    except Exception as exc:
        logger.debug(f"[rdma-stream] tracker init: {exc}")

    def _poll():
        try:
            # First the wait: the caller still writes the stream to the
            # database, and a short test must not end before that.
            while not stop_event.wait(_POLL_SECS):
                job = get_perftest_job(job_id)
                if job is None or job.get("finished_at") is not None:
                    break
            if stop_event.is_set():
                stop_perftest(job_id)
            if row is not None:
                _keep_result(row, get_perftest_job(job_id) or {})
        except Exception as exc:
            logger.warning(f"[rdma-stream] end of job {job_id[:8]}: {exc}")
        finally:
            if row is not None:
                tracker.remove_stream_by_id(interface, stream_id, only=row)
            future.set_result(None)

    t = threading.Thread(
        target=_poll, daemon=True,
        name=f"rdma-stream-poll-{stream_id[:8]}",
    )
    t.start()


def _keep_result(row: Dict[str, Any], job: Dict[str, Any]) -> None:
    """What the test said at its end, for the statistics of the stream."""
    row["tx_count"] = job.get("final_iterations") or 0
    result = {name: job.get(f"final_{name}")
              for name in ("bw_avg_gbps", "bw_peak_gbps", "msg_rate_mpps",
                           "lat_min_us", "lat_avg_us", "lat_max_us", "lat_p99_us")
              if job.get(f"final_{name}") is not None}
    if result:
        row["rdma_result"] = result
    if job.get("error"):
        row["last_error"] = job["error"]


def start_rdma_stream(
    stream_data: Dict[str, Any],
    interface: str,
    stop_event: threading.Event,
    tracker,
) -> Dict[str, Any]:
    """Spawn a perftest client for this stream + start a poll thread
    that mirrors stats into the tracker.

    Returns the same shape as the DPDK / Scapy launch paths:
      {"status": "started" | "error", "stream_id": ..., "error": ...,
       "rdma_job_id": ..., "engine": "rdma"}
    """
    from utils.rdma_perf import start_perftest
    from utils.rdma_handshake import register_half

    reason = rdma_compatibility_check(stream_data, interface)
    if reason:
        return {"status": "error", "error": reason,
                "engine": "rdma", "stream_id": stream_data.get("stream_id")}

    rdma_cfg = stream_data.get("rdma") or {}
    test = (rdma_cfg.get("test") or "send_bw").strip()
    opts = _opts_from_stream(stream_data, interface)

    result = start_perftest("client", test, opts, client_secs=_START_SECS)
    if result.get("status") != "started":
        error = str(result.get("error") or "perftest did not start")
        if "Couldn't connect" in error:
            error += (". No perftest server waits there. Start one on the peer: "
                      "it serves one test, and ends with it.")
        return {
            "status": "error",
            "error": error,
            "engine": "rdma",
            "stream_id": stream_data.get("stream_id"),
        }

    job_id = result["job_id"]
    # Register under a per-stream handshake_id so /api/rdma/handshakes
    # can show this stream alongside any Blast-RDMA-Flow pairings.
    handshake_id = f"stream:{stream_data.get('stream_id') or job_id[:8]}"
    register_half(
        handshake_id,
        role="client",
        job_id=job_id,
        test=test,
        device=str(opts.get("device") or ""),
        ib_port=int(opts.get("ib_port") or 1),
        listen_port=result["listen_port"],
        peer_addr=opts.get("peer_addr"),
        note=opts["note"],
    )

    # Register in tracker so the Streams tab sees it as running AND
    # so /api/traffic/stop can reach our stop_event when the operator
    # hits Stop. v0.5.141: this used to be inline; extracted into
    # `register_perftest_with_tracker` so Blast RDMA Flow / Topology
    # dialogs (which hit /api/rdma/perftest/start directly) can use
    # the same tracker plumbing.
    sid = stream_data.get("stream_id") or job_id
    register_perftest_with_tracker(
        tracker=tracker,
        stream_id=sid,
        job_id=job_id,
        interface=interface,
        stream_name=_name_of(stream_data),
        test=test,
        msg_size=int(opts["msg_size"]),
        stop_event=stop_event,
        peer_addr=opts.get("peer_addr"),
        rx_interface=stream_data.get("rx_interface"),
    )

    return {
        "status": "started",
        "stream_id": sid,
        "rdma_job_id": job_id,
        "handshake_id": handshake_id,
        "engine": "rdma",
        "listen_port": result["listen_port"],
        "tool": result.get("tool"),
    }
