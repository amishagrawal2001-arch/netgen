# multithreaded_traffic_gen.py
"""
Multithreaded traffic generator with optional DPDK/tx_worker backend.

- Keeps Scapy-based generators (Generic, RoCEv2, UEC) intact.
- Adds an early switch to a DPDK backend (tx_worker) when requested in stream_data.
  Set either `stream_data["engine"] == "dpdk"` or any of:
    stream_data["dpdk_enable"] / protocol_selection["dpdk_enable"] / "dpdk"/"use_dpdk"

- RX sniffer counts packets by embedded signature (Scapy path) OR by a tolerant
  L2/L3/L4 selector (DPDK path) so rx_count increases for both engines.
"""

import copy
import errno
import functools
import hashlib
import re
import time
import logging
import math
import os
import subprocess
import threading
import uuid

from scapy.all import sendp
from scapy.base_classes import Gen

from utils.helpers import is_interface_up
from utils.rocev2 import address_in_gid, generate_rocev2_packet, rocev2_values
from utils.uec import generate_uec_rocev2_packet, uec_payload
from utils.generic import (
    _apply_frame_size, build_generic_packet, get_packet_config, mean_frame_size, next_frame_size)
from utils.rdma_perf import start_ibperf_server
from utils.rdma_perf import perf_stats
from utils import pcap, udp_ports
from utils.udp import payload_pattern
from scapy.layers.inet import UDP
from scapy.layers.inet6 import IPv6
from utils.arp import generate_arp_packet
from utils.frames_in_turn import FramesInTurn
from utils.rx_socket import AllThatWaits, Frame, roomy_socket, wait_until_open
from utils.tx_line import AT_ONCE, tx_line

# ----- optional DPDK backend (utils/dpdk_tx_worker.py) -----
_DPDK_AVAILABLE = False
try:
    import utils.dpdk_tx_worker as _dpdk_backend  # drop-in sibling module
    _DPDK_AVAILABLE = hasattr(_dpdk_backend, "should_use_dpdk") and hasattr(_dpdk_backend, "run_stream")
except Exception as _e:
    _DPDK_AVAILABLE = False
    logging.debug("DPDK backend unavailable: %s", _e)


def _resolve_stream_name(stream_data, interface, stream_id):
    ps = (stream_data.get("protocol_selection") or {}) or {}

    def usable(v):
        if v is None:
            return False
        s = str(v).strip()
        # Treat placeholders as unset
        return s and s.lower() not in ("stream", "unnamed stream", "default")

    # explicit top-level fields (preferred)
    for k in ("name", "stream_name", "display_name", "title"):
        v = stream_data.get(k)
        if usable(v):
            return str(v)

    # UI-provided names inside protocol_selection
    for k in ("name", "stream_name"):
        v = ps.get(k)
        if usable(v):
            return str(v)

    # Fallback: Port / L4 [short-id]
    port = stream_data.get("port") or interface
    l4 = (stream_data.get("L4") or ps.get("L4") or "Any")
    sid = (str(stream_id) or "")[:8]
    return f"{port} / {l4} [{sid}]"




# ---------------------------
# Stream tracking
# ---------------------------
# How long a thread waits for another one that keeps the last counts of the same
# stream. With the 8 s that Stop waits, it is less than the 15 s of the client.
_LAST_COUNTS_TIMEOUT_S = 5.0

# A sender lets its receiver catch up when that reads packets that are older
# than this, but no longer than that. Linux closes a block after 0.1 s.
_RECEIVER_BEHIND_S = 0.3
_WAIT_FOR_RECEIVER_S = 2.0


class NumbersSeen:
    """What the numbers in the packets of a stream say. Each queue of a sender
    counts its packets from 0, so the highest number that came tells how many
    were sent up to there, and the packets that came how many of them are
    missing. That does not depend on when anything else was counted."""
    def __init__(self):
        self.lock = threading.Lock()
        self.sent = {}              # {queue of tx_worker, None for Scapy: number + 1}
        self.came = 0               # different ones
        self.all_numbered = True    # no packet was counted without a number
        self.checked = None         # when tx_worker last said: nothing dropped
        self.said = 0               # so often tx_worker has said its counts
        self.rose = {}              # {queue: (sent, at which of these it was new)}
        self.sockets = []           # of the receiver
        self.not_read = False       # it had to end before it had read all

    def add(self, queue, number):
        """The caller has the lock, and has looked that it did not come yet."""
        self.came += 1
        if number >= self.sent.get(queue, 0):
            self.sent[queue] = number + 1

    def _now(self):
        sent = sum(self.sent.values())
        return sent, max(0, sent - self.came)

    def worker_dropped(self, packets, queues=0):
        """tx_worker said how many packets it could not send. They have used
        up numbers, and must not look lost. It says this once a second, and
        each of its ``queues`` sends at least as often. When nothing comes of
        one while others go on, nobody knows how many of it are missing."""
        with self.lock:
            self.said += 1
            for queue in {b"%d" % n for n in range(queues)} | self.sent.keys():
                sent = self.sent.get(queue, 0)
                if queue not in self.rose or sent > self.rose[queue][0]:
                    self.rose[queue] = sent, self.said
            when = [said for _sent, said in self.rose.values()]
            known = self.sent and not packets and max(when) - min(when) < 2
            self.checked = self._now() if known else None

    def left_out(self):
        """So many packets came that the receiver was too slow for. Not all
        have to be of this stream."""
        return sum(one.left_out() for one in list(self.sockets))

    def too_slow(self):
        """Whether packets came that the receiver has not seen. Then nobody
        knows whether a packet that is missing was lost."""
        return self.not_read or self.left_out() > 0

    def not_seen(self):
        """How many packets came at the most that the receiver has not seen, or
        None when nobody knows it."""
        return None if self.not_read else self.left_out()

    def behind(self):
        """How many seconds the receiver is behind"""
        return max([one.behind() for one in list(self.sockets)], default=0)

    def read(self, too_slow=None):
        """(sent, missing), or None when the numbers do not tell it."""
        # First this: a packet that Linux leaves out now is missing later.
        too_slow = self.too_slow() if too_slow is None else too_slow
        with self.lock:
            if not self.sent or not self.all_numbered:
                return None
            seen = self._now() if self.sent.keys() <= {None} else self.checked
            return None if too_slow and seen and seen[1] else seen


class StreamTracker:
    def __init__(self):
        self.active_streams = []
        self.on_ended = None        # called with the row that will be removed
        self.lock = threading.Lock()
        self._sniffers = set()      # {(rx_interface, stream_id)}
        # {stream_id: its rows}. Changed only with the lock, and then as a
        # whole, so that a sender or receiver finds its row without it: with
        # 30 streams they all stood in line for the lock, for each packet, and
        # sent less than half of what they should.
        self._rows = {}
        # v0.5.383 (audit stats-X4): O(1) membership sidecar. Pre-
        # fix, `add_stream` did a full list-comprehension rebuild
        # of `active_streams` on every add to dedup; starting N
        # streams in a batch was O(N²) under `self.lock`, and
        # concurrent readers (`get_stream_stats` at line ~179)
        # blocked on the lock for the whole rebuild. The set gives
        # O(1) dup-check so add_stream now uses a targeted single
        # `pop(idx)` on collision (still O(n) tail-shift, but no
        # full allocation) — measurably cheaper AND holds the
        # lock for shorter windows.
        self._stream_keys = set()   # {(interface, stream_id)}

    def _index(self, stream_id):
        """Note which rows a stream has. The caller has the lock."""
        rows = tuple(s for s in self.active_streams if s.get("stream_id") == stream_id)
        if rows:
            self._rows[stream_id] = rows
        else:
            self._rows.pop(stream_id, None)

    # ---- sniffer registry ----
    def register_sniffer(self, rx_interface, stream_id):
        with self.lock:
            key = (rx_interface, stream_id)
            if key in self._sniffers:
                return False
            self._sniffers.add(key)
            return True

    def unregister_sniffer(self, rx_interface, stream_id):
        with self.lock:
            self._sniffers.discard((rx_interface, stream_id))

    # ---- stream rows (de-dupe by interface+stream_id) ----
    def add_stream(self, stream):
        with self.lock:
            sid = stream.get("stream_id")
            iface = stream.get("interface")
            # v0.5.383 (audit stats-X4): O(1) dup check via set,
            # O(n) targeted pop only on collision (was O(n) list
            # rebuild UNCONDITIONALLY per add — even the common
            # no-dup path allocated a fresh list).
            _key = (iface, sid)
            if _key in self._stream_keys:
                for _i, _s in enumerate(self.active_streams):
                    if _s.get("interface") == iface and _s.get("stream_id") == sid:
                        del self.active_streams[_i]
                        break
                # _stream_keys.discard happens in the .add below
                # via the set's idempotence — no need to remove
                # then re-add.
            self._stream_keys.add(_key)
            self.active_streams.append({
                "stream_id": sid,
                "interface": iface,
                "stream_name": stream.get("stream_name"),
                "stop_event": stream.get("stop_event"),
                "rx_thread": stream.get("rx_thread"),
                "rx_interface": stream.get("rx_interface"),
                "flow_tracking_enabled": stream.get("flow_tracking_enabled", False),
                "future": stream.get("future"),  # Track Future object to wait for thread completion
                "frame_size": stream.get("frame_size", 64),  # Store frame_size for statistics
                "card": stream.get("card"),     # that DPDK holds, see other_user_of()
                "together": stream.get("together"),     # started with others
                "tx_count": 0,
                "rx_count": 0,
                # v0.5.380 (audit stream-gen T5): RX-drain coordination
                # event. Set by the RX sniffer's `stopper()` after
                # `sniffer.stop()` completes. `on_stream_stopped` waits
                # on this before removing the tracker row, so the
                # `update_rx()` handler always finds the row alive
                # while packets are still being counted from libpcap
                # backlog. Pre-fix, `on_stream_stopped` slept 2 s AND
                # the stopper slept 2 s concurrently; the shorter of
                # the two determined whether tail packets were counted
                # or silently dropped when their tracker row
                # disappeared.
                "rx_drained_event": threading.Event(),
                "rx_lock": threading.Lock(),
            })
            self._index(sid)

    # ----- by-stream_id TX increment -----
    def update_tx_by_id(self, interface, stream_id, count=1):
        """Increment TX counter by count (default 1). Optimized for batch updates."""
        row = self.find_stream_by_id(interface, stream_id)
        if row is not None:
            row["tx_count"] += count        # only its own sender does that

    # ----- runtime engine + fallback markers (v0.2.77) -----
    def mark_runtime_engine(self, interface, stream_id, *,
                            runtime_engine=None, fallback_reason=None):
        """Annotate a tracked stream with its actual runtime engine
        and (when fallback happened) a one-line reason.

        Called from the launcher when the worker had to swap engines
        mid-flight — e.g. tx_worker exits with rc=100 (Broadcom ULP
        error) and we fall back to Scapy. The stats endpoint surfaces
        these so the GUI can show "Scapy (was DPDK)" in the Engine
        column and the operator stops wondering why throughput is lower.
        """
        with self.lock:
            for s in self.active_streams:
                if (s.get("interface") == interface
                        and s.get("stream_id") == stream_id):
                    if runtime_engine:
                        s["runtime_engine"] = runtime_engine
                    if fallback_reason:
                        s["runtime_fallback_reason"] = fallback_reason
                    return

    # ----- RX: count by stream_id (name only for UI map) -----
    def update_rx(self, rx_interface, stream_name, stream_id):
        rows = self._rows.get(stream_id)
        if rows:
            with rows[0]["rx_lock"]:        # it can have two receivers
                rows[0]["rx_count"] += 1

    # ----- getters -----
    def get_tx_count_by_id(self, interface, stream_id):
        with self.lock:
            for s in self.active_streams:
                if s["interface"] == interface and s["stream_id"] == stream_id:
                    return s.get("tx_count", 0)
            return 0

    def get_stream_stats(self, only=None):
        """Of all streams, or of the one with this id."""
        numbers = {}
        with self.lock:
            seen = {}
            out = []
            for s in self.active_streams:
                sid = s.get("stream_id")
                if only is not None and sid != only:
                    continue
                if sid in seen:
                    # Sent on two ports, with the same numbers.
                    numbers.pop(sid, None)
                    continue
                item = {
                    "stream_id": sid,
                    "interface": s.get("interface"),
                    "stream_name": s.get("stream_name"),
                    "rx_interface": s.get("rx_interface"),
                    "tx_count": s.get("tx_count", 0),
                    "rx_count": s.get("rx_count", 0),
                    "flow_tracking_enabled": s.get("flow_tracking_enabled", False),
                    "frame_size": s.get("frame_size", 64),  # Include frame_size in stats
                }
                # v0.2.77: surface runtime engine + runtime fallback reason
                # when the launcher had to swap engines mid-flight (e.g.
                # tx_worker rc=100 → Scapy). Optional; omitted from the
                # JSON when never set so the legacy shape stays clean.
                if s.get("runtime_engine"):
                    item["runtime_engine"] = s["runtime_engine"]
                if s.get("runtime_fallback_reason"):
                    item["runtime_fallback_reason"] = s["runtime_fallback_reason"]
                if s.get("worker_rate") is not None:    # what tx_worker sends now
                    item["tx_rate"] = s["worker_rate"]
                if s["interface"] in perf_stats:
                    item.update({
                        "ibperf_rate": perf_stats[s["interface"]]["rate"],
                        "ibperf_unit": perf_stats[s["interface"]]["unit"],
                        "ibperf_timestamp": perf_stats[s["interface"]]["timestamp"],
                    })
                item.update(seq_expected=None, seq_missing=None, rx_too_slow=False,
                            rx_left_out=None)
                if s.get("numbers"):
                    numbers[sid] = s["numbers"]
                seen[sid] = item
                out.append(item)
        # This asks Linux. Each receiver and each sender needs the lock for its
        # packets, and must not wait for that.
        for sid, one in numbers.items():
            left_out = one.not_seen()
            too_slow = left_out != 0
            sent, missing = one.read(too_slow) or (None, None)
            seen[sid].update(seq_expected=sent, seq_missing=missing,
                             rx_too_slow=too_slow, rx_left_out=left_out)
        return out

    def find_stream_by_id(self, interface, stream_id):
        for s in self._rows.get(stream_id, ()):
            if s["interface"] == interface:
                return s
        return None

    # v0.5.428 (streams bug 1): snapshot of every tracked
    # (interface, stream_id) pair. /api/streams/stats uses tracker
    # membership as its liveness signal; get_stream_stats() de-dups by
    # stream_id alone, so a stream_id tracked on two interfaces would
    # expose only one of its pairs there.
    def active_keys(self):
        with self.lock:
            return {
                (s.get("interface"), s.get("stream_id"))
                for s in self.active_streams
                if s.get("interface") and s.get("stream_id")
            }

    # v0.5.397 (audit stream-gen N1): atomic check-and-add. Pre-fix,
    # generate_packets did `existing = find_stream_by_id(...)` then
    # (with the lock released) `add_stream(...)` — same M2-shape
    # TOCTOU as launch_single_stream had before v0.5.396. If the
    # launcher's add_stream landed between the find and the add here,
    # add_stream's internal dedup would DELETE the launcher's row
    # (which carried the future, frame_size, etc.) and re-insert this
    # minimal one — silently dropping the launcher's Future handle so
    # the downstream Stop button appeared to succeed but the future
    # never resolved. Holds the lock across the whole check + insert
    # + set-registration cycle so no other thread can race.
    #
    # Returns (stream_row_dict, created_bool). When created_bool is
    # False, stream_row_dict is the EXISTING row (unmodified — this
    # is defensive registration, not overwrite). When True, the row
    # is the just-inserted one.
    def find_or_add_stream(self, stream):
        with self.lock:
            iface = stream.get("interface")
            sid = stream.get("stream_id")
            _key = (iface, sid)
            if _key in self._stream_keys:
                for s in self.active_streams:
                    if s.get("interface") == iface and s.get("stream_id") == sid:
                        return s, False
                # _stream_keys drift (shouldn't happen but be defensive)
                self._stream_keys.discard(_key)
            self._stream_keys.add(_key)
            _row = {
                "stream_id": sid,
                "interface": iface,
                "stream_name": stream.get("stream_name"),
                "stop_event": stream.get("stop_event"),
                "rx_thread": stream.get("rx_thread"),
                "rx_interface": stream.get("rx_interface"),
                "flow_tracking_enabled": stream.get(
                    "flow_tracking_enabled", False),
                "future": stream.get("future"),
                "frame_size": stream.get("frame_size", 64),
                "tx_count": 0,
                "rx_count": 0,
                "rx_drained_event": threading.Event(),
                "rx_lock": threading.Lock(),
            }
            self.active_streams.append(_row)
            self._index(sid)
            return _row, True

    # v0.5.397 (audit stream-gen N5): atomic field setter. Pre-fix,
    # callers did `row = find_stream_by_id(...)` (lock released), then
    # `row[key] = value` — if remove_stream_by_id fired between the
    # find and the write (e.g. a max_packets trip in
    # _maybe_stop_on_max), the write landed on a dict that was no
    # longer in active_streams, so downstream code trying to read it
    # via the tracker got the default (None / missing). Holds the
    # lock across find + write so the row is guaranteed live when
    # the field is set. Returns True if the row was found and the
    # field was written, False if the row is no longer tracked.
    def set_stream_field(self, interface, stream_id, key, value):
        with self.lock:
            for s in self.active_streams:
                if (s.get("interface") == interface
                        and s.get("stream_id") == stream_id):
                    s[key] = value
                    return True
        return False

    # v0.5.397 (audit stream-gen N2): atomic rx_debug attachment.
    # Pre-fix, register_sniffer's `for s in list(tracker.active_streams)`
    # loop bypassed self.lock entirely and raced with add/remove.
    # The surrounding `except Exception: pass` swallowed the resulting
    # RuntimeError silently so /api/streams/<id>/rx_debug sometimes
    # returned nothing with no log trace. Match by stream_id only (see
    # v0.5.265 F4 note: TX interface stored in `interface`, not RX
    # iface, so an (iface, sid) predicate would never match a
    # flow-tracked stream).
    def attach_rx_debug(self, stream_id, rx_debug):
        with self.lock:
            for s in self.active_streams:
                if s.get("stream_id") == stream_id:
                    s["rx_debug"] = rx_debug
                    return True
        return False

    def attach_numbers(self, stream_id, numbers):
        with self.lock:
            for s in self.active_streams:
                if s.get("stream_id") == stream_id:
                    s["numbers"] = numbers
                    return

    def worker_dropped(self, interface, stream_id, packets, queues=0):
        """See NumbersSeen.worker_dropped()."""
        row = self.find_stream_by_id(interface, stream_id)
        if row and row.get("numbers"):
            row["numbers"].worker_dropped(packets, queues)

    # v0.5.380 (audit stream-gen T5): signal that RX-sniffer drain
    # + teardown is complete for `stream_id`. Called from the RX
    # sniffer's `stopper()` (which knows rx_interface + stream_id
    # but not the TX interface). Sets the row's `rx_drained_event`
    # so `on_stream_stopped` can safely remove the row without
    # racing tail packets.
    def signal_rx_drained(self, stream_id):
        with self.lock:
            for s in self.active_streams:
                if s.get("stream_id") == stream_id:
                    _ev = s.get("rx_drained_event")
                    if _ev is not None:
                        try:
                            _ev.set()
                        except Exception:
                            pass
                    return

    def find_streams_by_name(self, interface, stream_name):
        """Find all streams with matching name on the given interface."""
        with self.lock:
            matches = []
            for s in self.active_streams:
                if s["interface"] == interface and s["stream_name"] == stream_name:
                    matches.append(s)
            return matches

    def remove_stream_by_id(self, interface, stream_id, only=None):
        """``only``: remove that row, but not the row of a new run that has
        the same id."""
        with self.lock:
            row = next(
                (s for s in self.active_streams
                 if s["interface"] == interface and s["stream_id"] == stream_id
                 and (only is None or only is s)), None)
            if row is None:
                return
            ends_already = row.get("ended")
            if ends_already is None:
                row["ended"] = threading.Event()
            # The same stream may still be sent on another port.
            goes_on = any(
                s["stream_id"] == stream_id and not s.get("ended")
                for s in self.active_streams)

        # While the row is here, the stream is not started again: what is kept
        # and cleaned up now cannot be that of a new run.
        if ends_already is not None:
            # Another thread keeps the last counts. Done twice, the second time
            # does not find the DPDK receiver any more, and its count was lost.
            ends_already.wait(_LAST_COUNTS_TIMEOUT_S)
        elif self.on_ended is not None and not goes_on:
            try:
                self.on_ended(row)
            except Exception as e:
                logging.warning(f"[STREAM] last counts of {stream_id} not kept: {e}")

        with self.lock:
            for _i, s in enumerate(self.active_streams):
                if s is row:
                    # Unregister sniffer if flow tracking was enabled
                    if row.get("flow_tracking_enabled") and row.get("rx_interface"):
                        self._sniffers.discard((row["rx_interface"], stream_id))
                    # v0.5.383 (audit stats-X4): targeted pop + set discard
                    # (was O(n) list-comp rebuild even for the common case
                    # where the row IS present exactly once).
                    del self.active_streams[_i]
                    self._stream_keys.discard((interface, stream_id))
                    self._index(stream_id)
                    break
        row["ended"].set()



stream_tracker = StreamTracker()


# ---------------------------
# Signature helpers (unique per packet) — Scapy path only
# ---------------------------
def _build_sig_pattern(stream_id: str):
    """v0.3.4: compile the signature-matching regex for the RX
    sniffer. Accepts BOTH packet formats produced by the two TX
    backends:
      * Scapy TX: ``[<stream_id>#<seq>]``
      * DPDK TX:  ``[<stream_id>/q<queue_id>#<seq>]``
    The optional ``/q\\d+`` segment is the only difference; the DPDK
    C-side worker (``resources/dpdk/tx_worker/tx_worker.c:223``)
    embeds the per-queue ID for debug visibility, but the RX path
    only cares about the stream ID. Pre-v0.3.4 the matcher was a
    fixed prefix that silently dropped DPDK packets — any flow-
    tracking stream with ``dpdk_enable=True`` showed ``rx_count=0``
    and reported 100% loss.

    Pure function — extracted from ``start_rx_counter`` so the
    pattern can have its own tests without spinning up the sniffer.
    Returns a compiled bytes regex. Its groups are the queue and the
    number; there is no number when the end of the mark is cut off. The third
    group is the number of a short mark, see _short_name().
    """
    return re.compile(
        rb"\[" + re.escape(stream_id.encode())
        + rb"(?:/q(\d+))?#(?:(\d+)\])?"
        + rb"|" + re.escape(_short_name(stream_id)) + rb"([\x00-\xff]{5})"
    )


# A frame of 64 bytes has no room for the whole mark. Then these 3 bytes stand
# there, 6 for the stream and 5 for the number.
_SHORT, _SHORT_LENGTH = b"\xa7NG", 14


@functools.lru_cache(maxsize=1024)
def _short_name(stream_id: str) -> bytes:
    return _SHORT + hashlib.blake2b(stream_id.encode(), digest_size=6).digest()


def _number_in(mark):
    """(queue, number) in what _build_sig_pattern() found, or None"""
    if mark is None:
        return None
    queue, number, short = mark.groups()
    if short is not None:
        return None, int.from_bytes(short, "big")
    return None if number is None else (queue, int(number))


# The mark of any stream, see _build_sig_pattern.
_ANY_SIG = re.compile(rb"\[[^\[\]#]{1,128}#\d+\]")


def _own_mark_starts(stream_id: str):
    """What the marks of a stream begin with. tx_worker cuts the id after 63
    bytes, and has an id for each process when several send one stream."""
    sid = stream_id.encode()
    return (b"[" + sid + b"#",
            b"[" + sid[:63] + b"/q",
            b"[" + (sid + b"_inst")[:63])


def _is_ours(frame: bytes, payload_of, own_starts):
    """Whether the mark in a packet is that of our stream. None when it has no
    mark, or one that is cut so short that it can be of either.
    ``payload_of()``: what comes after the UDP, TCP or ICMP header."""
    def is_own(mark):
        return mark.startswith(own_starts) or any(
            o.startswith(mark) for o in own_starts)

    marks = _ANY_SIG.findall(frame)
    if marks:
        return any(map(is_own, marks))
    # In a short frame both senders cut the mark to what fits, and end it with
    # one 0. A RoCEv2 frame has a checksum of 4 bytes after it.
    payload = payload_of()
    for end in (payload, payload[:-4]):
        if end[-_SHORT_LENGTH:].startswith(_SHORT):
            return False        # the caller has looked for our own
        mark = end[max(end.rfind(b"["), 0):-1]
        if mark.startswith(b"[") and end.endswith(b"\0") and b"\0" not in mark:
            if not is_own(mark):
                return False
            return True if len(mark) > 4 else None
    return None


def _plain(frame: bytes):
    """(flow, payload) of a frame with TCP or UDP right in IPv4 or IPv6. The
    flow is all that _tuple_match() can look at. None: another frame, which
    Scapy has to take apart, and that takes twenty times as long."""
    at = 12
    while frame[at:at + 2] in (b"\x81\x00", b"\x88\xa8"):
        at += 4
    kind, ip, tags = frame[at:at + 2], at + 2, frame[12:at]
    if kind == b"\x08\x00" and len(frame) >= ip + 20:
        l4 = ip + 4 * (frame[ip] & 15)
        end = ip + int.from_bytes(frame[ip + 2:ip + 4], "big")
        proto, addresses = frame[ip + 9], frame[ip + 12:ip + 20]
        if l4 < ip + 20 or frame[ip] >> 4 != 4 or frame[ip + 6] & 0x3f or frame[ip + 7]:
            return None                         # broken, or a part of a packet
    elif kind == b"\x86\xdd" and len(frame) >= ip + 40:
        l4 = ip + 40
        end = l4 + int.from_bytes(frame[ip + 4:ip + 6], "big")
        proto, addresses = frame[ip + 6], frame[ip + 8:ip + 40]
    else:
        return None
    if end > len(frame) or proto not in (6, 17) or end < l4 + (20 if proto == 6 else 8):
        return None
    if proto == 6:
        start = l4 + 4 * (frame[l4 + 12] >> 4)
        if not l4 + 20 <= start <= end:
            return None
    else:
        start, long = l4 + 8, int.from_bytes(frame[l4 + 4:l4 + 6], "big")
        if not 8 <= long <= end - l4:
            return None
        end = l4 + long
    return (frame[:12], tags, proto, addresses, frame[l4:l4 + 4]), frame[start:end]


def _start_of(pattern: bytes, load: bytes) -> int:
    """From where on a payload is the pattern of the user."""
    for start in range(len(load)):
        rest = len(load) - start
        if load.startswith(pattern[:rest], start) and \
                load[start:] == (pattern * (rest // len(pattern) + 1))[:rest]:
            return start
    return len(load)


def _write_mark(pkt, sig: bytes, short: bytes, pattern: bytes = b""):
    """Write the mark over the padding of a frame that has its size already,
    or the short one at its end. When that does not fit either, the mark is cut
    and ended with one 0, as tx_worker does. Without room there is no mark, and
    the addresses tell whose packet it is. ``pattern``: the padding, if it isn't
    zeros."""
    from scapy.layers.inet import UDP
    from scapy.packet import Raw
    last = pkt.lastlayer()
    if not isinstance(last, Raw):
        return pkt
    load = bytes(last.load)
    start = _start_of(pattern, load) if pattern else len(load.rstrip(b"\0"))
    if load[2:4] == b"\xff\xff" and UDP in pkt and pkt[UDP].dport == udp_ports.RDMA:
        start = max(start, 12)      # a RoCEv2 header can end with zeros
    room = len(load) - start
    if len(sig) > room >= len(short):
        last.load = load[:-len(short)] + short
    elif len(sig) > room:
        last.load = load[:start] + sig[:max(room - 1, 0)].ljust(room, b"\0")
    else:
        last.load = load[:start] + sig + load[start + len(sig):]
    return pkt


def _whole_mark(stream_id: str, seq: int) -> bytes:
    return f"[{stream_id}#{seq}]".encode()


def _short_mark(stream_id: str, seq: int) -> bytes:
    return _short_name(stream_id) + seq.to_bytes(_SHORT_LENGTH - 9, "big")


def _append_sig_with_seq(pkt, stream_id: str, seq: int, keep_size=False, pattern=b""):
    """``keep_size``: the frame was filled up to the size that was chosen, with
    the ``pattern`` of the user or with zeros."""
    from scapy.layers.inet import ICMP, IP, TCP, UDP
    from scapy.layers.inet6 import IPv6
    from scapy.packet import Raw

    sig = _whole_mark(stream_id, seq)
    if keep_size:
        return _write_mark(pkt, sig, _short_mark(stream_id, seq), pattern)

    # Check if packet has BTH (RoCEv2) - if so, append signature after BTH
    try:
        from scapy.contrib.roce import BTH
        if BTH in pkt:
            # For RoCEv2 with BTH, append signature as Raw payload after BTH
            # This preserves the BTH structure while still allowing RX tracking
            pkt = pkt / Raw(load=sig)
            return pkt
    except ImportError:
        pass  # BTH not available, continue with normal handling

    # Always embed a marker for any UDP payload; otherwise add/append Raw
    try:
        if UDP in pkt:
            up = bytes(getattr(pkt[UDP], "payload", b"") or b"")
            try:
                pkt[UDP].remove_payload()
            except Exception:
                pass
            # For RoCEv2, if payload starts with BTH-like binary data, append sig after it
            # Otherwise prepend sig (for backward compatibility)
            if len(up) >= 12 and up[:5] != b"RCV2|":  # Likely a BTH (12 bytes), not text
                pkt = pkt / Raw(load=(up + sig))  # Append signature after BTH
            else:
                pkt = pkt / Raw(load=(sig + up))  # Prepend signature (backward compat)
        else:
            if Raw in pkt and getattr(pkt[Raw], "load", None) is not None:
                try:
                    raw_load = bytes(pkt[Raw].load)
                    # If it looks like BTH (12+ bytes, not starting with text), append sig
                    if len(raw_load) >= 12 and raw_load[:5] != b"RCV2|":
                        pkt[Raw].load = raw_load + sig
                    else:
                        pkt[Raw].load = raw_load + sig  # Append for consistency
                except Exception:
                    pkt = pkt / Raw(load=sig)
            else:
                pkt = pkt / Raw(load=sig)
    except Exception:
        pkt = pkt / Raw(load=sig)

    # Recompute lengths/checksums
    if UDP in pkt:
        for fld in ("len", "chksum"):
            try: delattr(pkt[UDP], fld)
            except Exception: pass
    for layer in (TCP, ICMP):
        if layer in pkt:
            del pkt[layer].chksum

    if IP in pkt:
        try: del pkt[IP].len
        except Exception: pass
        try: del pkt[IP].chksum
        except Exception: pass

    if IPv6 in pkt:
        try: del pkt[IPv6].plen
        except Exception: pass

    return pkt



# ---------------------------
# RX sniffer (signature + tuple) with single-instance guard
# ---------------------------

def _marked_for_others(stream_id, l4, dport):
    """BPF for a packet over IPv4 that has the mark of another stream where the
    Scapy sender puts it. Streams often have the same addresses. Without this
    each receiver gets the packets of all of them, and 20 streams were too much."""
    def words(first, name):
        return " or ".join(f"{first}+{n}:{len(name[n:n + 4])}] != 0x{name[n:n + 4].hex()}"
                           for n in range(0, len(name), 4))

    # The short mark is at the end of the packet: 3 bytes, and 6 for the stream.
    end, name = f"ip[ip[2:2]-{_SHORT_LENGTH}", _short_name(stream_id)
    short = int.from_bytes(_SHORT, "big") << 8
    terms = [f"(ip[2:2] >= {28 + _SHORT_LENGTH} and {end}:4] & 0xffffff00 = {short:#x} "
             f"and ({words(end, name[:8])} or {end}+8:1] != {name[8]}))"]
    # The whole one is behind the header, or behind that of RoCEv2: "[", the 36
    # characters of the id, and "#" or, from tx_worker, "/".
    own = stream_id.encode()[:8]
    if len(own) == 8:
        header = {"tcp": "((tcp[12] & 0xf0) >> 2)"}.get(l4, "8")
        for start in [header] + (["20"] if l4 == "udp" and dport == udp_ports.RDMA else []):
            terms.append(
                f"(ip[2:2] >= 20 + {start} + 46 and {l4}[{start}] = 0x5b "
                f"and ({l4}[{start}+37] = 0x23 or {l4}[{start}+37] = 0x2f) "
                f"and ({words(f'{l4}[{start}+1', own)}))")
            # In a frame that is too short for both: "[", the beginning of the
            # id, and exactly one 0 at the end, see _is_ours().
            terms.append(
                f"(ip[2:2] >= 20 + {start} + 6 and ip[2:2] < 20 + {start} + 46 "
                f"and {l4}[{start}] = 0x5b and ip[ip[2:2]-1] = 0 and ip[ip[2:2]-2] != 0 "
                f"and ({words(f'{l4}[{start}+1', own[:4])}))")
    return " or ".join(terms)


def _build_bpf(selector, stream_id=None):
    """
    Build a compact BPF string.
    - ``stream_id``: leave out packets with the mark of another stream
    - Understands ipv4 + ipv6 (src_ip/dst_ip, src_ip6/dst_ip6)
    - If a VLAN is expected, widen to match both stripped and tagged paths:
        (<expr>) or (vlan and <expr>)
    """
    if not selector:
        return None

    # Build separate IPv4 and IPv6 expressions (they can't both be true)
    ip4_expr = None
    ip6_expr = None

    # L3 (IPv4)
    ip4_src = selector.get("src_ip")
    ip4_dst = selector.get("dst_ip")
    if ip4_src and ip4_dst:
        ip4_expr = f"(host {ip4_src} or host {ip4_dst})"
    elif ip4_src:
        ip4_expr = f"host {ip4_src}"
    elif ip4_dst:
        ip4_expr = f"host {ip4_dst}"

    # L3 (IPv6)
    ip6_src = selector.get("src_ip6")
    ip6_dst = selector.get("dst_ip6")
    if ip6_src and ip6_dst:
        ip6_expr = f"(host {ip6_src} or host {ip6_dst})"
    elif ip6_src:
        ip6_expr = f"host {ip6_src}"
    elif ip6_dst:
        ip6_expr = f"host {ip6_dst}"

    # Combine IPv4 and IPv6 with OR (packet can be either IPv4 OR IPv6, not both)
    l3_terms = []
    if ip4_expr:
        l3_terms.append(ip4_expr)
    if ip6_expr:
        l3_terms.append(f"(ip6 and {ip6_expr})")
    
    l3_expr = None
    if len(l3_terms) == 2:
        l3_expr = f"({l3_terms[0]} or {l3_terms[1]})"
    elif len(l3_terms) == 1:
        l3_expr = l3_terms[0]

    # L4
    l4 = (selector.get("l4") or "").lower()
    sport = selector.get("sport")
    dport = selector.get("dport")

    l4_expr = None
    if l4 == "icmp":
        l4_expr = "icmp or icmp6"
    elif l4 == "udp":
        if sport and dport:
            l4_expr = f"udp and ((src port {sport} and dst port {dport}) or (src port {dport} and dst port {sport}))"
        elif sport:
            l4_expr = f"udp and (src port {sport} or dst port {sport})"
        elif dport:
            l4_expr = f"udp and (src port {dport} or dst port {dport})"
        else:
            l4_expr = "udp"
    elif l4 == "tcp":
        if sport and dport:
            l4_expr = f"tcp and ((src port {sport} and dst port {dport}) or (src port {dport} and dst port {sport}))"
        elif sport:
            l4_expr = f"tcp and (src port {sport} or dst port {sport})"
        elif dport:
            l4_expr = f"tcp and (src port {dport} or dst port {dport})"
        else:
            l4_expr = "tcp"

    # Combine L3 and L4
    # Need to properly parenthesize L4 if it contains 'or' to avoid operator precedence issues
    inner_parts = []
    if l3_expr:
        inner_parts.append(f"({l3_expr})")
    if l4_expr:
        # Wrap L4 in parentheses if it contains 'or' to ensure proper precedence
        if " or " in l4_expr:
            inner_parts.append(f"({l4_expr})")
        else:
            inner_parts.append(l4_expr)
        if stream_id:
            inner_parts.append(f"not ({_marked_for_others(stream_id, l4, dport)})")
    
    if inner_parts:
        inner = " and ".join(inner_parts)
    else:
        # Nothing to filter on? fall back so lfilter() can do the work.
        inner = "arp or udp or tcp or icmp or icmp6"

    if selector.get("mpls"):
        # "udp" is not true for a frame with labels. A router on the way can
        # have taken them off.
        inner = f"ether proto 0x8847 or ({inner})"

    # If VLAN is configured, widen to match both tagged and stripped paths.
    if selector.get("vlan_id"):
        inner = f"({inner}) or (vlan and ({inner}))"

    logging.info(f"[RX] BPF applied: {inner}")
    return inner




def start_rx_counter(rx_interface, stream_name, stream_id, tracker: StreamTracker, stop_event, selector=None):
    """
    Single-instance RX sniffer with robust VLAN handling:
      - Only one sniffer per (rx_interface, stream_id).
      - If a VLAN is configured, create a temp VLAN sub-interface and SNIFF ON IT.
      - BPF widened automatically for VLAN.
      - Signature-first matching; tuple fallback.
    """
    from scapy.all import AsyncSniffer, Ether, get_if_hwaddr
    from scapy.layers.inet import UDP, TCP, IP, ICMP
    from scapy.layers.inet6 import ICMPv6EchoRequest
    from scapy.layers.inet6 import IPv6
    from scapy.layers.l2 import Dot1Q
    from scapy.config import conf
    import subprocess, time, logging
    from scapy.layers.l2 import ARP
    if not conf.use_pcap:       # each time it is set, Scapy looks at all cards again
        conf.use_pcap = True    # libpcap for proper BPF

    # ---- single-instance guard ----
    if not tracker.register_sniffer(rx_interface, stream_id):
        logging.info(f"[RX] sniffer already running on {rx_interface} for stream_id={stream_id}; skipping duplicate")
        return None

    # ---- selector ----
    sel = (selector or {}).copy()
    vlan_id = sel.get("vlan_id")

    # ---- ensure VLAN frames reach kernel, and sniff ON the sub-if if created ----
    created_vlan_subif = None
    sniff_iface = rx_interface
    if vlan_id:
        try:
            created_vlan_subif = _ensure_vlan_rx_visible(rx_interface, vlan_id)
            if created_vlan_subif:
                sniff_iface = created_vlan_subif
                logging.info(f"[RX] VLAN {vlan_id} visible via sub-interface '{created_vlan_subif}' (sniffing here)")
        except Exception:
            created_vlan_subif = None

    # ---- BPF (IPv4/IPv6 OR, VLAN-widened inside) ----
    final_bpf = _build_bpf(sel, stream_id)
    if not final_bpf:
        final_bpf = "udp or tcp or icmp or icmp6"
    logging.info(f"[RX] BPF applied on {sniff_iface}: {final_bpf}")

    # ---- local state ----
    # v0.3.4: signature matcher accepts BOTH packet formats produced
    # by the two TX backends:
    #   * Scapy TX (multithreaded_traffic_gen.py:~253):
    #         [<stream_id>#<seq>]
    #   * DPDK TX (resources/dpdk/tx_worker/tx_worker.c:223):
    #         [<stream_id>/q<queue_id>#<seq>]
    # Pre-v0.3.4 the matcher was `f"[{stream_id}#".encode()` — a
    # fixed prefix that only matched the Scapy format. Any stream
    # with flow tracking enabled AND dpdk_enable=True silently
    # showed rx_count=0 / loss=100% because the DPDK packets carried
    # the queue-id segment between `<stream_id>` and `#`.
    # Regex below tolerates the optional `/q<digit>+` segment so a
    # single sniffer matches both backends. stream_id is re.escape'd
    # because legitimate stream IDs can contain `.` (used as a wildcard
    # in regex otherwise).
    sig_pattern = _build_sig_pattern(stream_id)
    own_starts = _own_mark_starts(stream_id)
    try:
        local_mac = (get_if_hwaddr(sniff_iface) or "").lower()
    except Exception:
        local_mac = None

    seen_total = matched = sig_hits = tuple_hits = 0
    last_dbg = time.time()
    first_seen_ts = None
    relaxed_now = False
    auto_relax = bool(sel.pop("_auto_relax", True))
    enforce_inbound_only = bool(sel.pop("_enforce_inbound_only", False))
    # v0.5.397 (audit stream-gen N4): dual-sniffer counter races.
    # When the rescue sniffer starts (see below, ~line 972), both
    # AsyncSniffers dispatch into the SAME lfilter closure from
    # separate threads. `x += 1` on seen_total / matched / sig_hits /
    # tuple_hits is a non-atomic LOAD-ADD-STORE — under the GIL two
    # threads still interleave between load and store, so packets
    # were undercounted in rx_debug and in the periodic [RX-DBG]
    # log lines (payload counting via update_rx has its own lock
    # so the operator-visible rx_count was fine; only the
    # observability surface lied). This lock serializes the counter
    # updates; cost is trivial next to the packet-matching work.
    _counters_lock = threading.Lock()
    this = threading.local()    # what lfilter() found in the packet, for on_pkt()
    verdicts = {}               # {(flow, relaxed_now): what _tuple_match() said}

    # ---- helpers ----
    def _raw(pkt) -> bytes:
        try:
            return bytes(getattr(pkt, "original", None) or pkt)
        except Exception:
            return b""

    def _payload(pkt) -> bytes:
        for layer in (UDP, TCP, ICMP):
            if layer in pkt:
                return _raw(pkt[layer].payload)
        if ICMPv6EchoRequest in pkt:
            return pkt[ICMPv6EchoRequest].data
        return _raw(pkt.lastlayer())


    def _macs_match(pkt, src_mac_sel, dst_mac_sel, enforce_mac: bool, direction: str) -> bool:
        if not enforce_mac or not pkt.haslayer(Ether):
            return True
        ps, pd = (pkt[Ether].src or "").lower(), (pkt[Ether].dst or "").lower()
        if direction == "either":
            fwd_ok = ((src_mac_sel is None or ps == src_mac_sel) and (dst_mac_sel is None or pd == dst_mac_sel))
            rev_ok = ((src_mac_sel is None or pd == src_mac_sel) and (dst_mac_sel is None or ps == dst_mac_sel))
            return fwd_ok or rev_ok
        return ((src_mac_sel is None or ps == src_mac_sel) and (dst_mac_sel is None or pd == dst_mac_sel))

    def _ips_match(pkt, src_ip_sel, dst_ip_sel, direction: str) -> bool:
        if src_ip_sel is None and dst_ip_sel is None:
            return True
        if IP in pkt:
            ps, pd = pkt[IP].src, pkt[IP].dst
        elif IPv6 in pkt:
            ps, pd = pkt[IPv6].src, pkt[IPv6].dst
        else:
            return False
        if direction == "either":
            fwd_ok = ((src_ip_sel is None or ps == src_ip_sel) and (dst_ip_sel is None or pd == dst_ip_sel))
            rev_ok = ((src_ip_sel is None or pd == src_ip_sel) and (dst_ip_sel is None or ps == dst_ip_sel))
            return fwd_ok or rev_ok
        return ((src_ip_sel is None or ps == src_ip_sel) and (dst_ip_sel is None or pd == dst_ip_sel))

    def _ports_match_udp(pkt, sport_sel, dport_sel, relaxed: bool, direction: str) -> bool:
        if UDP not in pkt:
            return False
        ps, pd = int(pkt[UDP].sport), int(pkt[UDP].dport)
        if sport_sel is None and dport_sel is None:
            return True
        if direction == "either":
            fwd_ok = ((sport_sel is None or ps == sport_sel) and (dport_sel is None or pd == dport_sel))
            rev_ok = ((sport_sel is None or pd == sport_sel) and (dport_sel is None or ps == dport_sel))
            if relaxed:
                if sport_sel is not None and (ps == sport_sel or pd == sport_sel): return True
                if dport_sel is not None and (ps == dport_sel or pd == dport_sel): return True
            return fwd_ok or rev_ok
        if relaxed:
            if sport_sel is not None and ps == sport_sel: return True
            if dport_sel is not None and pd == dport_sel: return True
        return ((sport_sel is None or ps == sport_sel) and (dport_sel is None or pd == dport_sel))

    def _tuple_match(pkt) -> bool:
        nonlocal relaxed_now
        if not sel and not relaxed_now:
            return False

        # Optional inbound-only drop
        if enforce_inbound_only and local_mac and pkt.haslayer(Ether):
            try:
                if (pkt[Ether].dst or "").lower() != local_mac:
                    return False
            except Exception:
                pass

        # VLAN tolerant: if Dot1Q present AND selector has vlan_id, require match
        exp_vlan = sel.get("vlan_id")
        if exp_vlan is not None and Dot1Q in pkt:
            try:
                if int(pkt[Dot1Q].vlan) != int(exp_vlan):
                    return False
            except Exception:
                return False

        if not _macs_match(pkt, sel.get("src_mac"), sel.get("dst_mac"),
                           bool(sel.get("enforce_mac", False)), sel.get("direction", "either")):
            return False

        # v0.5.265 (audit stream-gen F6): pre-fix ran BOTH v4 and v6
        # `_ips_match` when either selector field was populated —
        # but a wire packet is either IPv4 OR IPv6, so exactly one
        # match was against the wrong-family layer and returned
        # False, dragging the AND-combined result to False. Any
        # dual-stack stream config that populated both v4 and v6
        # selectors got 0 tuple-matches (signature match papered
        # over pure-Scapy streams; DPDK streams that relied on
        # tuple fallback showed rx_count=0). Short-circuit by
        # layer presence: only run the check that matches the
        # packet's actual family.
        _has_v4 = any(k in sel and sel[k] for k in ("src_ip", "dst_ip"))
        _has_v6 = any(k in sel and sel[k] for k in ("src_ip6", "dst_ip6"))
        if _has_v4 or _has_v6:
            _dir = sel.get("direction", "either")
            _pkt_is_v6 = pkt.haslayer(IPv6)
            _pkt_is_v4 = pkt.haslayer(IP) and not _pkt_is_v6
            if _pkt_is_v6 and _has_v6:
                if not _ips_match(pkt, sel.get("src_ip6"), sel.get("dst_ip6"), _dir):
                    return False
            elif _pkt_is_v4 and _has_v4:
                if not _ips_match(pkt, sel.get("src_ip"), sel.get("dst_ip"), _dir):
                    return False
            elif _pkt_is_v6 and _has_v4 and not _has_v6:
                # Selector is IPv4-only but packet is IPv6 — no match.
                return False
            elif _pkt_is_v4 and _has_v6 and not _has_v4:
                # Selector is IPv6-only but packet is IPv4 — no match.
                return False
            # If packet has neither IP layer, fall through to L4 check.

        l4 = (sel.get("l4") or "").lower()
        if l4 == "udp" or relaxed_now:
            return UDP in pkt if relaxed_now else _ports_match_udp(
                pkt, sel.get("sport"), sel.get("dport"),
                bool(sel.get("relaxed", False)), sel.get("direction", "either")
            )
        elif l4 == "tcp":
            if TCP not in pkt:
                return False
            ps, pd = int(pkt[TCP].sport), int(pkt[TCP].dport)
            ssel, dsel = sel.get("sport"), sel.get("dport")
            # Not the other way round: without a mark that is an answer.
            return (ssel is None or ps == ssel) and (dsel is None or pd == dsel)
        elif l4 == "icmp":
            return ICMP in pkt or ICMPv6EchoRequest in pkt
        if ARP in pkt:
            return True
        return True

    # ---- lfilter + callback ----
    def lfilter(pkt):
        nonlocal seen_total, matched, sig_hits, tuple_hits, last_dbg, first_seen_ts, relaxed_now
        if first_seen_ts is None:
            first_seen_ts = time.time()

        # 1) signature path first (Scapy TX embeds tag). The frame as it came,
        # and only once: this runs for each packet, also of other streams.
        frame = _raw(pkt)
        packet = pkt.packet if isinstance(pkt, Frame) else lambda: pkt
        this.mark = mark = sig_pattern.search(frame)
        # 2) tuple path, not for a packet with the mark of another stream: with
        # the same addresses and ports (the stream window proposes them) each
        # stream counted those of the other.
        by_tuple = False
        if mark is None:
            flow, payload = _plain(frame) or (None, None)
            ours = _is_ours(frame, lambda: _payload(packet()) if flow is None else payload, own_starts)
            by_tuple = ours
            if ours is None:
                known = flow is not None and (flow, relaxed_now)
                by_tuple = verdicts.get(known) if known else None
                if by_tuple is None:
                    by_tuple = _tuple_match(packet())
                    if known:
                        if len(verdicts) >= 4096:       # addresses that count up
                            verdicts.clear()
                        verdicts[known] = by_tuple

        # v0.5.397 (audit stream-gen N4): all counter mutations go
        # under _counters_lock so the primary + rescue sniffers'
        # increments don't clobber each other.
        with _counters_lock:
            seen_total += 1
            rx_debug["seen_total"] = seen_total
            if mark is not None:
                sig_hits += 1
                rx_debug["sig_hits"] = sig_hits
            elif by_tuple:
                tuple_hits += 1
                rx_debug["tuple_hits"] = tuple_hits
            if mark is not None or by_tuple:
                matched += 1
                rx_debug["matched"] = matched
                _log_now = matched <= 5
                _snap_sig, _snap_tuple = sig_hits, tuple_hits
                _snap_seen, _snap_relaxed = seen_total, relaxed_now
        if mark is not None or by_tuple:
            if _log_now:
                logging.info(f"[RX-MATCH] {'tuple' if by_tuple else 'signature'} on {sniff_iface} (seen={_snap_seen}, sig={_snap_sig}, tuple={_snap_tuple}, relaxed={_snap_relaxed})")
            return True

        # 3) after 2s without matches, relax to any UDP (useful for RoCEv2)
        if auto_relax and not relaxed_now and first_seen_ts and (time.time() - first_seen_ts) >= 2.0 and matched == 0:
            with _counters_lock:
                # Re-check inside lock — another thread may have won the race
                if not relaxed_now and matched == 0:
                    relaxed_now = True
                    rx_debug["relaxed_now"] = True
                    _log_relaxed = True
                else:
                    _log_relaxed = False
            if _log_relaxed:
                logging.warning(f"[RX] auto-relax enabled on {sniff_iface}: counting any UDP frames (no signature)")

        # periodic debug
        now = time.time()
        with _counters_lock:
            _do_dbg = seen_total in (1, 100, 1000) or (now - last_dbg) >= 2.0
            if _do_dbg:
                last_dbg = now
                _snap_seen, _snap_matched = seen_total, matched
                _snap_sig, _snap_tuple = sig_hits, tuple_hits
                _snap_relaxed = relaxed_now
        if _do_dbg:
            logging.info(f"[RX-DBG] {sniff_iface}: seen={_snap_seen} matched={_snap_matched} sig={_snap_sig} tuple={_snap_tuple} relaxed={_snap_relaxed}")
        return False

    # v0.4.1 per-seq dedup: when both the primary (sub-iface) and
    # rescue (base) sniffers see the same packet, we don't want to
    # double-count rx_count. Each Scapy-built packet carries
    # `[<stream_id>#<seq>]` in payload (Raw); we extract the seq and
    # only increment rx_count once per seq.
    #
    # v0.5.381 (audit stream-gen U3): O(n)→O(1) eviction. Pre-fix,
    # the set-only approach evicted by rebuilding a fresh set with
    # the newer half on every _SEQ_CAP overflow — an O(n/2)
    # allocation + copy. At 500 kpps and _SEQ_CAP=50k, this fired
    # every ~50 ms and produced ms-level GIL-holding stalls (visible
    # as rate wobble on the receiving side). New shape: deque with
    # `maxlen` for O(1) LRU eviction of the oldest seq, plus a
    # sidecar set for O(1) membership. When the deque discards
    # its oldest, we drop the same seq from the set — total O(1)
    # per packet, no periodic stall.
    from collections import deque
    _SEQ_CAP = 50_000
    _seen_seqs_set = set()
    _seen_seqs_order = deque(maxlen=_SEQ_CAP)
    numbers = NumbersSeen()     # of this run; the next one has its own
    without = [0, 0]            # packets without a number, of each sniffer

    # v0.4.3 rx_debug snapshot: a dict mirrored into the stream
    # tracker entry so /api/streams/<id>/rx_debug can read it WITHOUT
    # the sniffer thread having to expose its locals. Updated in
    # lfilter via the existing counter increments. Bypassing the
    # tracker lock here is safe because Python dict writes/reads of
    # int values are atomic for CPython under the GIL and the
    # REST handler only READS — staleness by a few ms is fine for
    # an observability endpoint.
    rx_debug = {
        "sniff_iface": sniff_iface,
        "base_iface": rx_interface,
        "vlan_subif_created": created_vlan_subif,
        "bpf": final_bpf,
        "signature_pattern": sig_pattern.pattern.decode(errors="replace"),
        "seen_total": 0,
        "matched": 0,
        "sig_hits": 0,
        "tuple_hits": 0,
        "relaxed_now": False,
        "rescue_active": False,    # set True when rescue sniffer starts
        "started_at": time.time(),
    }
    # Attach to the tracker entry so the REST handler can find it.
    # v0.5.265 (audit stream-gen F4): the tracker stores the TX
    # interface in `interface`, not the RX iface. Pre-fix, the
    # second predicate `s.get("interface") == rx_interface`
    # NEVER matched — flow tracking requires
    # rx_interface != interface — so `rx_debug` was never
    # attached and the /api/streams/<id>/rx_debug REST handler
    # always returned nothing. stream_id is unique across all
    # streams; dropping the interface predicate is safe.
    #
    # v0.5.397 (audit stream-gen N2): pre-fix, this did
    # `for s in list(tracker.active_streams)` — snapshotting the
    # list WITHOUT holding tracker.lock. list() races with add/
    # remove and can raise `RuntimeError: dictionary changed size
    # during iteration` (or worse, silently miss the row we just
    # added). The surrounding `except: pass` swallowed the error
    # so /api/streams/<id>/rx_debug sometimes returned nothing
    # with no log trace of the failure. attach_rx_debug does the
    # search + set under a single lock, and logs a debug line if
    # the row isn't present (so future audits can spot regressions).
    if not tracker.attach_rx_debug(stream_id, rx_debug):
        logging.debug(
            f"[RX] attach_rx_debug: no tracker row for stream_id="
            f"{stream_id} on '{rx_interface}' — rx_debug endpoint "
            f"will return empty for this stream"
        )
    tracker.attach_numbers(stream_id, numbers)

    def on_pkt(_pkt, sniffer_no=0):
        # Per-seq dedup so the dual-sniff doesn't inflate rx_count.
        seq = _number_in(this.mark)
        if seq is None:
            numbers.all_numbered = False
            # Both sniffers get a tagged packet. Without a number only the
            # one that has more of them counts.
            with numbers.lock:
                without[sniffer_no] += 1
                if without[sniffer_no] <= without[1 - sniffer_no]:
                    return
        else:
            # Each queue of tx_worker counts from 0.
            queue, number = seq
            with numbers.lock:
                if seq in _seen_seqs_set:
                    return  # already counted from the other sniffer
                # v0.5.381 (audit stream-gen U3): O(1) LRU eviction.
                # Deque with maxlen auto-drops the OLDEST seq when
                # we exceed _SEQ_CAP. We mirror that drop into the
                # set so membership stays consistent. Both ops are
                # O(1), no periodic O(n/2) rebuild stall.
                if len(_seen_seqs_order) == _SEQ_CAP:
                    _oldest = _seen_seqs_order[0]
                    # The append below will bump _oldest out; drop
                    # it from the set now so the set stays in sync.
                    _seen_seqs_set.discard(_oldest)
                _seen_seqs_order.append(seq)
                _seen_seqs_set.add(seq)
                numbers.add(queue, number)
        # Count against the original rx_interface key to keep UI stable
        tracker.update_rx(rx_interface, stream_name, stream_id)

    # ---- start sniffer ----
    # v0.5.397 (audit stream-gen N3): wrap primary sniffer start in
    # a try/except that rolls back register_sniffer + VLAN sub-iface
    # bump on failure. Pre-fix, register_sniffer added the
    # (rx_interface, stream_id) key to the tracker's _sniffers set
    # BEFORE AsyncSniffer.start(), and _ensure_vlan_rx_visible had
    # already bumped _VLAN_SUBIF_REFS[sub]. If sniffer.start() then
    # raised (libpcap OOM, iface hiccup, permission denied), the
    # exception propagated to generate_packets — but the tracker
    # still thought a sniffer was registered on that key, so every
    # subsequent register_sniffer for the same stream_id returned
    # False (permanent "sniffer already running" until server
    # restart), AND the VLAN sub-iface refcount was retained so
    # _release_vlan_subif would never reach 0 and the sub-iface
    # leaked forever on that host. On srv06's weeks-long uptime this
    # accumulated. Rollback both on any exception, then re-raise so
    # the caller sees the real failure.
    rx_socket = roomy_socket(numbers.sockets)
    is_open = threading.Event()
    sniffer = AsyncSniffer(
        iface=sniff_iface,
        prn=on_pkt,
        store=False,
        filter=final_bpf,
        lfilter=lfilter,
        promisc=True,
        L2socket=rx_socket,
        session=AllThatWaits,
        started_callback=is_open.set,
    )
    try:
        sniffer.start()
        if not wait_until_open(sniffer, is_open):
            logging.error(f"[RX] The receiver of '{stream_name}' did not open {sniff_iface}")
    except Exception as _start_exc:
        logging.error(
            f"[RX] primary sniffer start failed on {sniff_iface} "
            f"for stream_id={stream_id}: {_start_exc} — rolling "
            f"back register_sniffer and VLAN sub-iface bump"
        )
        try:
            tracker.unregister_sniffer(rx_interface, stream_id)
        except Exception as _unreg_exc:
            logging.warning(
                f"[RX] rollback unregister_sniffer failed: {_unreg_exc}"
            )
        if created_vlan_subif:
            try:
                _release_vlan_subif(created_vlan_subif)
            except Exception as _rel_exc:
                logging.warning(
                    f"[RX] rollback _release_vlan_subif "
                    f"'{created_vlan_subif}' failed: {_rel_exc}"
                )
        raise
    logging.info(f"RX sniffer started on {sniff_iface} for stream '{stream_name}' (stream_id={stream_id})")

    # v0.4.1 fallback sniffer: when we created a VLAN sub-interface
    # and sniff on it, ALSO start a rescue sniffer on the base
    # interface to handle the case where TX side didn't actually add
    # the Dot1Q tag (operator-reported bug from the field: stream
    # config said VLAN:Tagged but tcpdump on enp181 showed untagged
    # frames; sub-iface sniffer saw nothing forever).
    #
    # Both sniffers feed into the same handler. Dedup happens by
    # signature seq tracking (see the _handle_with_dedup wrapper
    # below) — each [<stream_id>#<seq>] only contributes once to
    # rx_count regardless of which sniffer caught it.
    rescue_sniffer = None
    if created_vlan_subif:
        try:
            is_open = threading.Event()
            rescue_sniffer = AsyncSniffer(
                iface=rx_interface,        # the BASE interface
                filter=final_bpf,
                prn=lambda pkt: on_pkt(pkt, 1),
                store=False,
                lfilter=lfilter,
                promisc=True,
                L2socket=rx_socket,
                session=AllThatWaits,
                started_callback=is_open.set,
            )
            rescue_sniffer.start()
            wait_until_open(rescue_sniffer, is_open)
            rx_debug["rescue_active"] = True
            logging.info(
                f"[RX] Rescue sniffer started on base '{rx_interface}' "
                f"(primary on '{sniff_iface}') — catches frames where TX "
                f"didn't add the VLAN tag despite config saying tagged"
            )
        except Exception as e:
            logging.warning(f"[RX] Rescue sniffer start failed on {rx_interface}: {e}")
            rescue_sniffer = None

    # ---- stopper cleanup ----
    def stopper():
        stop_event.wait()
        # v0.4.4: drain period BEFORE stopping the sniffers. When the
        # operator clicks Stop, TX thread halts immediately but in-flight
        # packets from its last batch (and ones already in the NIC TX
        # ring) take a moment to reach the wire + cross to the RX side
        # + work through the kernel to libpcap. Without a drain, the
        # sniffer stops first and those last packets never count.
        #
        # Operator-reported bug on svl-d-ai-srv04: TX=13,312 / RX=12,983
        # (2.47% loss) on a stream that should be lossless. The 329-
        # packet shortfall matches exactly the typical 200-500 packets
        # in-flight when a ~500 pps Scapy stream is killed mid-batch.
        #
        # 2 sec at 500 pps = up to 1000 packets of drain capacity.
        # Negligible delay on the operator's stop-click experience.
        try:
            import time as _t
            _t.sleep(2.0)
            # What still waits in the sockets has come, too.
            give_up_at = _t.monotonic() + 2
            while (any(one.waits() for one in numbers.sockets)
                    and _t.monotonic() < give_up_at):
                _t.sleep(.05)
            numbers.not_read = any(one.waits() for one in numbers.sockets)
            rx_debug["left_out"] = numbers.left_out()
            if numbers.too_slow():
                logging.warning(
                    f"[RX] The receiver of '{stream_name}' on {sniff_iface} was "
                    f"too slow for {rx_debug['left_out'] or 'the last'} packets "
                    f"that came. So packets of this stream that were not received "
                    f"may not be lost. The DPDK receiver is faster.")
        except Exception as e:
            logging.debug(f"[RX Sniffer] drain: {e}")
        # Stop primary
        try:
            sniffer.stop()
        except Exception as e:
            logging.warning(f"[RX Sniffer] stop() error on {sniff_iface}: {e}")
        # Stop rescue (if started)
        if rescue_sniffer is not None:
            try:
                rescue_sniffer.stop()
            except Exception as e:
                logging.warning(f"[RX Sniffer] rescue stop() error on {rx_interface}: {e}")
        try:
            tracker.unregister_sniffer(rx_interface, stream_id)
        except Exception:
            pass
        # v0.4.1: ref-counted release. Pre-fix raw `ip link delete`
        # broke when two streams shared the same VLAN sub-iface — the
        # second stream's sniffer became a zombie.
        if created_vlan_subif:
            _release_vlan_subif(created_vlan_subif)
        # v0.5.380 (audit stream-gen T5): signal that RX drain +
        # sniffer teardown is complete so `on_stream_stopped` may
        # now remove the tracker row without racing tail packets.
        # Uses `signal_rx_drained(stream_id)` — this scope only
        # knows rx_interface + stream_id, not the TX interface.
        try:
            tracker.signal_rx_drained(stream_id)
        except Exception as _e:
            logging.debug(f"[RX Sniffer] signal_rx_drained skipped: {_e}")
        logging.info(f"RX sniffer stopped on {sniff_iface} for '{stream_name}'")

    threading.Thread(target=stopper, daemon=True).start()
    return sniffer


# ---------------------------
# Lifecycle
# ---------------------------
def on_stream_stopped(interface, stream_id, reason="manual"):
    stream = stream_tracker.find_stream_by_id(interface, stream_id)
    if not stream:
        return

    stream_name = stream.get("stream_name")
    rx_interface = stream.get("rx_interface")
    flow_tracking_enabled = stream.get("flow_tracking_enabled", False)

    # v0.5.265 (audit stream-gen F1): signal the RX sniffer / stopper
    # thread that this stream is done. Pre-fix, `on_stream_stopped`
    # removed the tracker row and slept 2 s but NEVER called
    # `stop_event.set()`. The RX sniffer's `stopper()` thread was
    # blocked on `stop_event.wait()`, so it only fired on the two
    # Scapy paths that set the event before break (max-packets
    # reached / duration expired). Every DPDK exit (success OR
    # failure), every Scapy error path, and every operator Stop
    # left the primary AsyncSniffer, the rescue AsyncSniffer, the
    # daemon stopper thread, and the `_VLAN_SUBIF_REFS[<iface>.<vid>]`
    # counter incremented FOREVER. Restart the same stream 30 times
    # → 30 zombie sniffers on the same iface + a subif
    # `_release_vlan_subif` will never delete.
    _stop_evt = stream.get("stop_event")
    if _stop_evt is not None:
        try:
            _stop_evt.set()
        except Exception as _e:
            logging.debug(f"[STREAM-STOP] stop_event.set() raised: {_e}")
    stream["all_sent"] = True       # it still waits for the last packets to come
    _far = getattr(stream.get("numbers"), "is_far", False)     # another server counts
    if _far:
        stream["numbers"].sent_all.set()

    if flow_tracking_enabled and rx_interface != interface:
        # v0.5.380 (audit stream-gen T5): coordinate RX drain via
        # `rx_drained_event` instead of a blind 2s sleep. The
        # sniffer's `stopper()` sleeps 2s to drain in-flight
        # packets, then calls `sniffer.stop()`, then calls
        # `tracker.signal_rx_drained(stream_id)`. Waiting on that
        # event here guarantees the tracker row stays alive
        # THROUGHOUT the drain window — pre-fix, both slept 2s
        # concurrently and whichever `time.sleep(2)` returned
        # first raced `remove_stream_by_id` against the tail
        # packets still landing in `update_rx`.
        #
        # Timeout=5s bounds the wait in case the sniffer thread
        # is wedged (e.g. libpcap hang); prefer eventual removal
        # over indefinite tracker leak. Matches the pattern used
        # by v0.5.265 F1 for `stop_event`.
        _row = stream_tracker.find_stream_by_id(interface, stream_id)
        _drained_evt = _row.get("rx_drained_event") if _row else None
        if _drained_evt is not None:
            logging.info(
                f"RX drain wait (event) for stream '{stream_name}' "
                f"on {rx_interface}"
            )
            _most = 10.0 if _far else 5.0
            _got = _drained_evt.wait(timeout=_most)
            if _got:
                logging.info(
                    f"RX drain complete for stream '{stream_name}' "
                    f"on {rx_interface}"
                )
            else:
                logging.warning(
                    f"RX drain timeout ({_most:.0f}s) for stream '{stream_name}' "
                    f"on {rx_interface} — tail packets may be lost. "
                    f"Sniffer thread may be wedged."
                )
        else:
            # Fallback for streams without the event field (e.g.
            # a mid-upgrade tracker row). Preserves pre-v0.5.380
            # behavior.
            logging.info(f"RX grace period 2s for stream '{stream_name}' on {rx_interface}")
            time.sleep(2)
            logging.info(f"RX sniffer fully stopped for stream '{stream_name}' on {rx_interface}")

    logging.info(f"Stream stopped: {stream_id} on {interface} (reason={reason})")
    stream_tracker.remove_stream_by_id(interface, stream_id, only=stream)


# ---------------------------
# Rate calc
# ---------------------------
_RATE_TYPES = {     # the short names are those of utils.dpdk_tx_worker, too
    "packets per second (pps)": "Packets Per Second (PPS)", "pps": "Packets Per Second (PPS)",
    "bit rate (mbps)": "Bit Rate (Mbps)", "bit rate": "Bit Rate (Mbps)",
    "bitrate": "Bit Rate (Mbps)", "mbps": "Bit Rate (Mbps)",
    "bit rate (bps)": "Bit Rate (bps)", "bps": "Bit Rate (bps)",
    "load (%)": "Load (%)", "load": "Load (%)", "percent": "Load (%)",
    "line rate": "Line Rate", "line-rate": "Line Rate", "linerate": "Line Rate", "line": "Line Rate",
}


def rate_type_name(given):
    """The usual name of a rate type. One that is not known stays as it is."""
    given = str(given or "").strip()
    return _RATE_TYPES.get(given.lower(), given)


def calculate_interval(rate_type, stream_data, default_size=64):
    """
    Returns (interval_seconds_between_batches, batch_size).
    Robustly resolves rate from stream_rate_control, top-level, protocol_selection, or tx_rate.
    Accepts 'Packets Per Second (PPS)', 'Bit Rate', 'Bit Rate (bps)', 'Bit Rate (Mbps)', 'Load (%)', 'Line Rate'.
    
    A rate in bits of frames of several sizes (Random, IMIX) goes by their average.
    """
    try:
        rate_control = stream_data.get("stream_rate_control", {}) or {}
        ps = stream_data.get("protocol_selection", {}) or {}
        tx_rate = stream_data.get("tx_rate", {}) or {}

        def pick(*vals, default=0):
            for v in vals:
                if v is None:
                    continue
                s = str(v).strip()
                if s == "":
                    continue
                try:
                    return float(s)
                except Exception:
                    continue
            return default

        def pick_int(*vals, default=0):
            return int(pick(*vals, default=default))

        def at_least_one(exact):    # 0.5 Mbit/s was 0, and nothing was sent
            return max(1, int(exact)) if exact > 0 else 0

        def _rated_size():
            if (ps.get("frame_type") or stream_data.get("frame_type")) in ("Random", "IMIX"):
                return mean_frame_size(stream_data)
            return pick_int(stream_data.get("frame_size"), ps.get("frame_size"), default=default_size)

        rt = rate_type_name(rate_type)
        pps = 0         # also of a type that is not known: that was line rate

        if rt == "Packets Per Second (PPS)":
            # Check normalized values first (from stream_rate_control), then fall back to tx_rate
            pps = at_least_one(pick(
                rate_control.get("stream_pps_rate"),
                stream_data.get("stream_pps_rate"),
                ps.get("stream_pps_rate"),
                tx_rate.get("pps") if isinstance(tx_rate, dict) else None,
                default=0
            ))
            logging.info(f"[Rate Calc] PPS mode - rate_control={rate_control.get('stream_pps_rate')}, stream_data={stream_data.get('stream_pps_rate')}, ps={ps.get('stream_pps_rate')}, tx_rate={tx_rate.get('pps') if isinstance(tx_rate, dict) else None}, resolved={pps}")

        elif rt in ("Bit Rate (bps)", "Bit Rate (Mbps)"):
            br = pick(
                rate_control.get("stream_bit_rate"),
                stream_data.get("stream_bit_rate"),
                ps.get("stream_bit_rate"),
                tx_rate.get("bps") if rt == "Bit Rate (bps)" else tx_rate.get("mbps"),
                default=0
            )
            frame_size = _rated_size()
            bytes_per_packet = max(frame_size + 20, 1)
            bit_rate_bps = br * 1_000_000 if rt == "Bit Rate (Mbps)" else br
            pps = at_least_one(bit_rate_bps / (bytes_per_packet * 8))

        elif rt == "Load (%)":
            load = pick(
                rate_control.get("stream_load_percentage"),
                stream_data.get("stream_load_percentage"),
                ps.get("stream_load_percentage"),
                tx_rate.get("percent"),
                default=0
            )
            # v0.5.265 (audit stream-gen F2): scale from real link
            # speed + frame size. Pre-fix `int((125_000 * load) / 100)`
            # was two bugs in one: (a) the constant `125_000` is
            # ~10x off from a 1 GbE line rate at 64 B (1.488 Mpps ≈
            # 14 880 per 1%), and (b) it doesn't consider `frame_size`
            # OR the actual iface speed — a 100 GbE Load-100% would
            # produce ~64 Mbps L1 regardless. Same class the DPDK
            # path fixed in v0.5.253. Mirror that logic here.
            _iface_for_speed = (
                stream_data.get("interface")
                or stream_data.get("rx_port")
                or ps.get("interface")
                or ""
            )
            _speed_mbps = 0
            try:
                with open(f"/sys/class/net/{_iface_for_speed}/speed") as _sf:
                    _v = int(_sf.read().strip())
                    if _v > 0:
                        _speed_mbps = _v
            except Exception:
                pass
            _frame_size = _rated_size()
            if _speed_mbps <= 0:
                # The window says the same beside the rate.
                _speed_mbps = 1000
                logging.warning(
                    f"[Rate] Load %: the speed of {_iface_for_speed!r} is not "
                    f"known, 1 Gbit/s is assumed. Use PPS or Bit Rate."
                )
            _l1_bytes = max(60, int(_frame_size)) + 20  # preamble + IFG
            _line_pps = max(1, (_speed_mbps * 1_000_000) // (_l1_bytes * 8))
            pps = at_least_one((_line_pps * load) / 100)
            logging.info(
                f"[Rate] Load % mode: iface={_iface_for_speed} "
                f"speed={_speed_mbps}Mbps frame_size={_frame_size} "
                f"load={load}% → line_pps={_line_pps:,} → pps={pps:,}"
            )

        elif rt == "Line Rate":
            pps = None

        if pps is None:
            # "Line Rate" mode — TX loop is expected to fire in
            # tight-loop batching mode (interval=0, batch=1 → hot
            # loop). This is the intended behavior; DO NOT confuse
            # with the pps<=0 case below.
            return 0.0, 1

        if pps <= 0:
            # v0.5.265 (audit stream-gen F3): pre-fix returned
            # `(0.0, 1)` — the TX loop then never slept (interval
            # was 0) and hot-spun sendp on a 1-packet batch, so
            # "PPS=0 / Load=0%" (operator asked for NO traffic)
            # actually saturated the interface. Signal "do not
            # send" by returning batch_size=0; every send site
            # guards on `if batch_size > 0` (F3 fix companion).
            logging.warning(
                f"[Rate] PPS is zero or invalid ({pps!r}) — stream "
                "will not emit packets. Set a positive PPS / Mbps / "
                "Load % OR pick 'Line Rate' to flood the interface."
            )
            return 1.0, 0

        # Ten batches in a second, up to 100000 packets/s. With larger ones, low
        # rates came in bursts, and the rate in the statistics went up and down
        # by a quarter: one second has 3 batches of 25, the next one has 5.
        batch_size = min(max(pps // 10, 1), 10_000 if pps <= 1_000_000 else 20_000)
        # Calculate interval: time between batches to achieve target pps
        # For 1000 pps with batch_size=100: interval = 100/1000 = 0.1 seconds
        interval = batch_size / max(pps, 1)
        logging.info(f"[Rate] resolved_pps={pps}, batch_size={batch_size}, interval={interval:.6f}s")
        return interval, batch_size

    except Exception as e:
        logging.warning(f"[Rate] interval calc error: {e}")
        return 1.0, 0       # nothing, and not as fast as it can


# ---------------------------
# RX selector builder (for DPDK path / no signature)
# ---------------------------
# v0.4.1: VLAN sub-interface lifecycle reference counting. The pre-fix
# code created and deleted sub-interfaces 1-to-1 with stream start/stop
# calls. If two streams both wanted VLAN-N visible on the same base
# iface (e.g. stream B starts before stream A finishes), the FIRST stop
# would delete the sub-iface while the second was still using it — its
# sniffer became a zombie bound to a non-existent device, silently
# stopped counting RX. The operator-observed bug: rx_count stayed at 0
# even though traffic was flowing.
#
# Fix: ref-count by sub-interface name. _ensure_vlan_rx_visible
# increments on each ensure; _release_vlan_subif decrements; the
# actual `ip link delete` runs only when the count reaches 0.
_VLAN_SUBIF_REFS: dict = {}
_VLAN_SUBIF_LOCK = threading.Lock()
# v0.5.265 (audit stream-gen F5): remember which VLAN sub-interfaces
# existed BEFORE we touched them so `_release_vlan_subif` doesn't
# delete an operator's pre-existing sub-iface on refcount → 0.
# Pre-fix, refcount always started at 0 on first ensure; the paired
# release then unconditionally ran `ip link delete <sub>` — any
# sub-iface the operator had provisioned (routing, MTU, IP config)
# was destroyed silently on the first stream stop.
_VLAN_SUBIF_EXISTING: set = set()


_VLAN_CONFIG = "/proc/net/vlan/config"
_NET = "/sys/class/net"
# v0.5.432: the mark on a port that the receiver made. What is above is lost
# with a restart of the server. The port then counted as the operator's: it
# stayed for good, and no device could have that VLAN on that card.
_RECEIVER_ALIAS = "netgen receiver"


def is_receiver_vlan(name: str) -> bool:
    try:
        with open(f"{_NET}/{name}/ifalias") as alias:
            return alias.read().strip() == _RECEIVER_ALIAS
    except OSError:
        return False


def remove_left_receiver_vlans() -> list:
    """At the start of the server, when nothing is received yet."""
    import os, subprocess
    try:
        left = [name for name in sorted(os.listdir(_NET)) if is_receiver_vlan(name)]
    except OSError:
        return []
    for name in left:
        subprocess.run(["ip", "link", "delete", name], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    return left


def _vlan_port_of(card: str, vlan_id: int) -> str | None:
    """The port that Linux has already for this VLAN of a card, by any name.
    A device has one, and Linux allows no second one."""
    try:
        with open(_VLAN_CONFIG) as config:
            for line in config:
                name, *more = (part.strip() for part in line.split("|"))
                if more == [str(int(vlan_id)), card]:
                    return name
    except OSError:
        pass        # no VLAN at all
    return None


def _ensure_vlan_rx_visible(rx_iface: str, vlan_id: int) -> str | None:
    """
    For drivers that drop VLAN-tagged frames unless the VLAN is configured, create
    an ephemeral VLAN sub-interface (rx_iface.<vlan_id>) and bring it up.
    Returns the created subif name or None.

    v0.4.1: bumps a refcount per sub-iface name so concurrent streams
    sharing the same VLAN don't fight over deletion. Caller MUST pair
    each successful return with a _release_vlan_subif() call when its
    sniffer stops.
    """
    import subprocess, os
    if vlan_id is None:
        return None
    sub = _vlan_port_of(rx_iface, vlan_id) or f"{rx_iface}.{int(vlan_id)}"
    try:
        # If it already exists, just bring it up.
        # v0.5.265 (audit F5): remember pre-existing subif on first
        # sight so release doesn't destroy operator's own.
        rc = subprocess.run(["ip", "link", "show", sub], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        already_existed = rc.returncode == 0
        if not already_existed:
            made = subprocess.run(["ip", "link", "add", "link", rx_iface, "name", sub, "type", "vlan", "id", str(int(vlan_id))],
                                  check=False, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            if made.returncode:
                logging.warning(f"[RX] no port for VLAN {vlan_id} of {rx_iface}, so the receiver "
                                f"looks at {rx_iface} itself: {(made.stderr or '').strip()}")
                return None
            subprocess.run(["ip", "link", "set", "dev", sub, "alias", _RECEIVER_ALIAS],
                           check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["ip", "link", "set", sub, "up"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with _VLAN_SUBIF_LOCK:
            _first_sight = sub not in _VLAN_SUBIF_REFS
            _VLAN_SUBIF_REFS[sub] = _VLAN_SUBIF_REFS.get(sub, 0) + 1
            new_count = _VLAN_SUBIF_REFS[sub]
            # v0.5.265 (audit stream-gen F5): only mark
            # "operator-owned" on the FIRST ensure for a given name
            # in this process. Later ensures for the same subif
            # WILL see rc=0 from `ip link show` (because we created
            # it on the first ensure), and that must NOT be
            # interpreted as "operator owns it".
            if already_existed and _first_sight and not is_receiver_vlan(sub):
                _VLAN_SUBIF_EXISTING.add(sub)
        logging.debug(f"[VLAN-subif] {sub} refcount={new_count} after ensure (first_sight={_first_sight}, pre-existing={already_existed})")
        return sub
    except Exception:
        return None


def _diagnose_tx_vlan(interface: str, sample_pkt, vlan_id_expected) -> None:
    """v0.4.3 TX-side VLAN diagnostic.

    Operator-reported bug from svl-d-ai-srv04: stream config said
    VLAN:Tagged + vlan_id=10, but tcpdump on the receive side showed
    untagged frames. The Scapy builder DOES add Dot1Q correctly
    (verified by code reading + the per-packet test), so the tag
    must be getting stripped somewhere downstream. The two known
    culprits:

      1. Mellanox / Intel hardware VLAN insertion offload
         (``tx-vlan-offload: on`` in ethtool -k) — the NIC firmware
         REMOVES the Dot1Q layer from the frame and re-inserts it
         from skb->vlan_tci. If the kernel doesn't populate
         vlan_tci (Scapy's raw sendp path doesn't), the tag is
         lost entirely. This is the most common cause and the one
         that bit the operator.
      2. An intermediate switch / bridge stripping VLAN tags it
         doesn't recognize.

    This helper logs a one-shot diagnostic at stream startup so
    operators see both the built-packet structure AND the iface
    offload state and can correlate. No behaviour change, no extra
    runtime cost (single log lines, runs once per stream).

    Run it BEFORE the TX loop. Safe to call on any packet type;
    just reads layer presence."""
    import subprocess as _sp
    try:
        from scapy.layers.l2 import Dot1Q
    except Exception:
        return
    try:
        has_dot1q = (Dot1Q in sample_pkt) if sample_pkt is not None else False
        wire_vid = None
        if has_dot1q:
            try:
                wire_vid = int(sample_pkt[Dot1Q].vlan)
            except Exception:
                pass
        if vlan_id_expected is not None and int(vlan_id_expected) > 0:
            if not has_dot1q:
                logging.warning(
                    f"[TX-VLAN] stream config says VLAN tagged "
                    f"(vlan_id={vlan_id_expected}) but the built packet "
                    f"does NOT contain a Dot1Q layer — wire will be "
                    f"untagged. Check the Scapy builder path."
                )
            else:
                logging.info(
                    f"[TX-VLAN] built packet carries Dot1Q vlan={wire_vid} "
                    f"on iface={interface}"
                )
    except Exception as e:
        logging.debug(f"[TX-VLAN] layer-check failed: {e}")

    # Check ethtool offload state — if tx-vlan-offload is on, the NIC
    # will strip the Dot1Q from the frame and re-insert from skb
    # metadata, which Scapy's sendp path doesn't populate. Result:
    # tag lost on wire.
    try:
        r = _sp.run(["ethtool", "-k", interface],
                    capture_output=True, text=True, timeout=3)
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                if "tx-vlan-offload" in line.lower():
                    state = line.split(":", 1)[-1].strip().split()[0].lower()
                    if state == "on" and vlan_id_expected and int(vlan_id_expected) > 0:
                        logging.warning(
                            f"[TX-VLAN] iface {interface} has "
                            f"tx-vlan-offload=on — Mellanox/Intel firmware "
                            f"may strip Dot1Q tags from Scapy frames. "
                            f"To force software tagging: "
                            f"`ethtool -K {interface} txvlan off` "
                            f"(then restart the stream)."
                        )
                    else:
                        logging.info(
                            f"[TX-VLAN] iface {interface} "
                            f"tx-vlan-offload={state}"
                        )
                    break
    except (FileNotFoundError, _sp.TimeoutExpired):
        pass  # ethtool missing or slow — non-fatal
    except Exception as e:
        logging.debug(f"[TX-VLAN] ethtool check failed: {e}")


def _release_vlan_subif(sub: str) -> None:
    """v0.4.1 lifecycle: decrement refcount on a VLAN sub-interface;
    only run `ip link delete` when the count hits 0. Safe to call
    with a sub name that was never ensured (no-op)."""
    import subprocess
    if not sub:
        return
    with _VLAN_SUBIF_LOCK:
        count = _VLAN_SUBIF_REFS.get(sub, 0)
        # v0.5.265 (audit stream-gen F5): if the subif existed
        # BEFORE we first saw it, leave it alone — it belongs to
        # the operator, not to us.
        was_pre_existing = sub in _VLAN_SUBIF_EXISTING
        if count <= 1:
            _VLAN_SUBIF_REFS.pop(sub, None)
            _VLAN_SUBIF_EXISTING.discard(sub)
            should_delete = not was_pre_existing
        else:
            _VLAN_SUBIF_REFS[sub] = count - 1
            should_delete = False
            new_count = count - 1
    if should_delete:
        try:
            subprocess.run(["ip", "link", "delete", sub],
                           check=False, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            logging.info(f"[VLAN-subif] {sub} deleted (refcount reached 0)")
        except Exception as e:
            logging.warning(f"[VLAN-subif] delete failed for {sub}: {e}")
    elif was_pre_existing and count <= 1:
        logging.info(
            f"[VLAN-subif] {sub} refcount reached 0 but PRE-EXISTED "
            f"before this session — leaving alone (operator-owned)"
        )
    else:
        logging.debug(f"[VLAN-subif] {sub} refcount={new_count} after release")

def _kernel_driver_name(iface: str) -> str | None:
    import os
    p = f"/sys/class/net/{iface}/device/driver"
    if not os.path.exists(p):
        return None
    try:
        return os.path.basename(os.path.realpath(p))
    except Exception:
        return None

def _build_rx_selector_for_stream(stream_data, force_udp=False, dpdk_hint=False):
    ps = (stream_data.get("protocol_selection") or {}) or {}
    pd = (stream_data.get("protocol_data") or {}) or {}
    mac_pd  = (pd.get("mac")  or {}) or {}
    ipv4_pd = (pd.get("ipv4") or {}) or {}
    ipv6_pd = (pd.get("ipv6") or {}) or {}
    udp_pd  = (pd.get("udp")  or {}) or {}
    tcp_pd  = (pd.get("tcp")  or {}) or {}
    vlan_pd = (pd.get("vlan") or {}) or {}

    def _changes(fields, name):
        """Whether an address is another one in each packet. Then the receiver
        must not look for the first one."""
        return str(fields.get(f"{name}_mode") or "Fixed").strip().lower() != "fixed"

    def _pick(*vals, default=None):
        for v in vals:
            if v is None: continue
            s = str(v).strip()
            if s != "": return s
        return default

    def _pick_int(*vals):
        for v in vals:
            try:
                if v is None: continue
                s = str(v).strip()
                if s == "": continue
                return int(float(s))
            except Exception:
                continue
        return None

    src_mac = _pick(mac_pd.get("mac_source_address"),
                    stream_data.get("mac_source_address"),
                    stream_data.get("mac_src"), stream_data.get("mac_source"))
    dst_mac = _pick(mac_pd.get("mac_destination_address"),
                    stream_data.get("mac_destination_address"),
                    stream_data.get("mac_dst"), stream_data.get("mac_destination"))

    # v0.4.5: VLAN sub-interface should only be created when the stream
    # is ACTUALLY configured as tagged. Pre-fix the selector pulled
    # vlan_id from protocol_data.vlan.vlan_id regardless of the top-
    # level `VLAN` field — and the GUI defaults vlan_id to "1" even
    # for "VLAN: Untagged" streams. Result: every flow-tracking stream
    # silently created a phantom `<rx_iface>.1` sub-interface that
    # showed up in the Interface Stats table and confused operators.
    # Now: only set vlan_id when stream's top-level VLAN field
    # explicitly says Tagged / Stacked / TaggedStacked. For Untagged
    # streams (or missing field), vlan_id=None → no sub-iface created.
    vlan_field = (
        str(ps.get("VLAN") or stream_data.get("VLAN") or "")
        .strip().lower()
    )
    if vlan_field in ("tagged", "stacked", "taggedstacked", "tagged+stacked"):
        vlan_id = _pick(vlan_pd.get("vlan_id"), stream_data.get("vlan_id"))
        try:
            vlan_id = int(vlan_id) if vlan_id not in (None, "", "0") else None
        except Exception:
            vlan_id = None
    else:
        vlan_id = None

    # IPv4 + IPv6 candidates
    src_ip  = _pick(ipv4_pd.get("ipv4_source"), stream_data.get("src_ip"))
    dst_ip  = _pick(ipv4_pd.get("ipv4_destination"), stream_data.get("dst_ip"))
    src_ip6 = _pick(ipv6_pd.get("ipv6_source"), stream_data.get("src_ipv6"))
    dst_ip6 = _pick(ipv6_pd.get("ipv6_destination"), stream_data.get("dst_ipv6"))

    l3 = (_pick(ps.get("L3"), stream_data.get("L3")) or "").lower()
    if l3 == "ipv4": src_ip6 = dst_ip6 = None
    if l3 == "ipv6": src_ip = dst_ip = None
    if _changes(ipv4_pd, "ipv4_source"): src_ip = None
    if _changes(ipv4_pd, "ipv4_destination"): dst_ip = None
    if _changes(ipv6_pd, "ipv6_source"): src_ip6 = None
    if _changes(ipv6_pd, "ipv6_destination"): dst_ip6 = None
    # tx_worker goes by these numbers alone, whatever the mode is.
    counts = _dpdk_backend._resolve_count_flags(stream_data) if dpdk_hint else []
    if "--src-ip-count" in counts: src_ip = None
    if "--dst-ip-count" in counts: dst_ip = None

    l4 = _pick(stream_data.get("L4"), ps.get("L4"))
    l4 = (l4 or "").strip().lower()

    if l4 == "rocev2":
        dst_ip = dst_ip6 = None     # these go to the destination GID
        gids = (stream_data.get("protocol_data") or {}).get("rocev2") or {}
        if address_in_gid(gids, "source", gids.get("rocev2_source_gid"), l3 == "ipv6"):
            src_ip = src_ip6 = None     # and come from the source GID
    kind = l4
    # Treat RoCEv2/UEC as UDP for the sniffer path
    if l4 in ("rocev2", "uec"):
        l4 = "udp"
    if force_udp or dpdk_hint:
        l4 = "udp"

    # The window keeps the fields of all protocols, so take those of the one
    # that is sent.
    if kind in ("rocev2", "uec") and not dpdk_hint:
        sport, dport = None, udp_ports.RDMA     # whatever the UDP fields say
    else:
        name, ports_pd = ("tcp", tcp_pd) if l4 == "tcp" else ("udp", udp_pd)
        sport = _pick_int(ports_pd.get(f"{name}_source_port"),
                          stream_data.get(f"{name}_source_port"),
                          stream_data.get(f"{name}_sport")) or None
        dport = _pick_int(ports_pd.get(f"{name}_destination_port"),
                          stream_data.get(f"{name}_destination_port"),
                          stream_data.get(f"{name}_dport")) or None
        # For DPDK hint we ensure a narrow tuple
        if dpdk_hint:
            sport, dport = sport or udp_ports.SOURCE, dport or udp_ports.DESTINATION
        if ports_pd.get(f"{name}_increment_source_port") or "--src-port-count" in counts:
            sport = None
        if ports_pd.get(f"{name}_increment_destination_port") or "--dst-port-count" in counts:
            dport = None

    return {
        "src_mac": (src_mac or "").lower() or None,
        "dst_mac": (dst_mac or "").lower() or None,
        "vlan_id": vlan_id,
        "mpls": (ps.get("L2") or stream_data.get("L2")) == "MPLS",
        "src_ip": src_ip, "dst_ip": dst_ip,
        "src_ip6": src_ip6, "dst_ip6": dst_ip6,
        "l4": l4 if l4 in ("udp", "tcp", "icmp") else None,
        "sport": sport, "dport": dport,
        "direction": "either",
        "relaxed": True,
        "enforce_mac": False,
        # robust defaults for both kernel and DPDK cases
        "ignore_vlan_in_bpf": False,
        "prefer_simple_bpf": bool(dpdk_hint),
    }




# ---------------------------
# Generator
# ---------------------------
class _Batch(list, Gen):
    """Frames to send. It counts those that went out: when the queue of the port
    is full, for example, sending ends with an error in the middle. After Stop it
    ends: a batch can take many seconds, and the receiver waits only a few for
    what is on its way."""
    sent = 0

    def __init__(self, frames, stop_event):
        super().__init__(frames)
        self.stop_event, self.stopped = stop_event, False

    def send(self, line):
        while self.sent < len(self) and not self.stop_event.is_set():
            self.sent += line.send(self[self.sent:self.sent + AT_ONCE])

    def __iter__(self):     # for sendp()
        for frame in list.__iter__(self):
            if self.stop_event.is_set():
                self.stopped = True
                return
            yield frame
            self.sent += 1


def _why_not_sent(error, interface):
    """In words, for the one who looks at the stream."""
    number = getattr(error, "errno", None)
    if number == errno.EMSGSIZE:
        mtu = pcap.mtu_of(interface)
        return (f"Frames larger than the MTU of {interface}{f' ({mtu})' if mtu else ''} are not sent. "
                "Choose smaller frames, or raise its MTU: right-click the port in the server list.")
    if number in (errno.ENETDOWN, errno.ENODEV, errno.ENXIO):
        return f"Nothing is sent: {interface} is {'down' if number == errno.ENETDOWN else 'not there'}."
    return f"{interface} did not take all frames: {error}"


# How _dpdk_backend.run_stream() ends when tx_worker could not even begin.
_NO_PROGRAM, _NO_LIBRARY = 3, 127


def _why_no_tx_worker():
    """Why the DPDK program can't run on this server, or None."""
    program = _dpdk_backend._resolve_tx_worker_bin()
    if not program or not os.path.exists(program):
        return "the DPDK program tx_worker is not on this server; install DPDK"
    try:
        libraries = _dpdk_backend.resolve_dpdk_ld_library_path(
            os.environ.get("LD_LIBRARY_PATH", ""))
        said = subprocess.run(["ldd", program], capture_output=True, text=True, timeout=5,
                              env={**os.environ, "LD_LIBRARY_PATH": libraries}).stdout
    except (OSError, subprocess.SubprocessError):
        return None         # tx_worker says it itself then
    missing = [line.split()[0] for line in said.splitlines() if "not found" in line]
    return missing and (f"the DPDK program tx_worker finds no {missing[0]} on this "
                        f"server; install DPDK again") or None


def engine_for(stream_data, interface):
    """("dpdk" or "scapy", why it is not DPDK as asked or None): what sends
    this stream from this port of this server."""
    engine, reason = _dpdk_backend.resolve_engine(stream_data, interface)
    if engine == "dpdk":
        reason = _why_no_tx_worker()
    return ("scapy" if reason else engine), reason


def _the_nth(pkt_cfg, index):
    """The addresses and ports of a packet, for build_generic_packet()."""
    return {name: values[index % len(values)] for name, values in (
        (name, pkt_cfg[key]) for name, key in (
            ("vlan_id", "vlan_ids"),
            ("src_mac", "mac_src_list"), ("dst_mac", "mac_dst_list"),
            ("src_ip", "ipv4_src_list"), ("dst_ip", "ipv4_dst_list"),
            ("src_ipv6", "ipv6_src_list"), ("dst_ipv6", "ipv6_dst_list"),
            ("tcp_sport", "tcp_sport_list"), ("tcp_dport", "tcp_dport_list"),
            ("tcp_seq", "tcp_seq_list"),
            ("udp_sport", "udp_sport_list"), ("udp_dport", "udp_dport_list")))}


# So many different packets of a stream are kept, to be sent again in turn.
KEPT_PACKETS = 2048


def _different(*lists):
    """After how many packets the addresses, ports ... begin again."""
    return math.lcm(*(len(one) or 1 for one in lists))


MOST_ADDRESSES = 1_000_000      # of one field: Scapy has a list of them


def check_packets(stream_data):
    """Build the first and the last packet that Scapy would send for a stream.
    Raises what is wrong with it. Later that would only end the stream."""
    stream = copy.deepcopy(stream_data)     # some builders write into it
    chosen = stream.get("protocol_selection") or {}
    l4 = (stream.get("L4") or chosen.get("L4") or "").strip()
    if l4 == "RoCEv2" and stream.get("use_ibperf"):
        return
    for part in (stream.get("protocol_data") or {}).values():
        for name, count in (part.items() if isinstance(part, dict) else ()):
            if name.endswith("_count") and len(str(count)) > 6 and int(count) > MOST_ADDRESSES:
                raise ValueError(f"{name} is {str(count)[:20]}, and the most is {MOST_ADDRESSES:,}")
    payload_pattern(stream)
    if l4 not in ("RoCEv2", "UEC") and \
            (stream.get("L3") or chosen.get("L3") or "").strip() == "ARP":
        bytes(generate_arp_packet(stream))
        return
    pkt_cfg = get_packet_config(stream)
    for index in (0, -1):
        one = _the_nth(pkt_cfg, index)
        if l4 == "RoCEv2":
            bytes(generate_rocev2_packet(stream, pkt_cfg=pkt_cfg, index=index)[0])
        elif l4 == "UEC":
            uec = stream.get("uec") or (stream.get("protocol_data") or {}).get("uec") or {}
            bytes(generate_uec_rocev2_packet(
                one["src_mac"], one["dst_mac"], int(uec.get("qp_start", 1000)),
                int(uec.get("pasid_start", 5000)), stream, src_ip=one["src_ip"],
                dst_ip=one["dst_ip"], src_ipv6=one["src_ipv6"], dst_ipv6=one["dst_ipv6"]))
        else:
            bytes(build_generic_packet(stream, pkt_cfg, **one))


def generate_packets(stream_data, interface, stop_event):
    """
    Generate packets for a single stream on `interface`, or send the PCAP file
    of the stream. Works for Generic, RoCEv2, UEC.
    If the stream requests DPDK (engine="dpdk" or dpdk_enable=True) and the
    dpdk_tx_worker backend is available, this will hand off to tx_worker.
    """
    logging.info(f"[TX] Starting packet generation for interface '{interface}'")
    # Ensure ID & a stable, non-placeholder name
    stream_id = stream_data.get("stream_id", str(uuid.uuid4()))
    stream_name = _resolve_stream_name(stream_data, interface, stream_id)
    stream_data["stream_id"] = stream_id
    stream_data["name"] = stream_name
    stream_data["stream_name"] = stream_name
    
    # Log frame_size for debugging
    protocol_selection = stream_data.get("protocol_selection", {}) or {}
    frame_size = (protocol_selection.get("frame_size") or 
                 stream_data.get("frame_size") or 
                 64)
    frame_type = (protocol_selection.get("frame_type") or 
                 stream_data.get("frame_type") or 
                 "Fixed")
    try:
        frame_size = int(frame_size)
    except (ValueError, TypeError):
        frame_size = 64
    logging.info(f"[TX] Stream '{stream_name}' frame_type={frame_type}, frame_size={frame_size} bytes")

    flow_tracking_enabled = bool(stream_data.get("flow_tracking_enabled", False))
    max_packets = int(stream_data.get("max_packets", 0))  # 0 => unlimited

    # Normalize rx_port - handle "Same as TX Port" and various formats
    rx_port = stream_data.get("rx_port") or interface
    if isinstance(rx_port, str):
        # Handle "Same as TX Port" - use TX interface
        if "Same as TX Port" in rx_port or rx_port.strip() == "Same as TX Port":
            rx_interface = interface
        else:
            # Extract interface name from various formats: "TG X - Port: interface", "Port: interface", "interface"
            rx_interface = str(rx_port).split("Port:")[-1].strip()
            if not rx_interface or rx_interface == rx_port:
                # If no "Port:" found, use the whole string as interface name
                rx_interface = str(rx_port).strip()
    else:
        rx_interface = interface
    stream_data["rx_interface"] = rx_interface
    recorded = pcap.settings_of(stream_data)
    if rx_interface == interface or recorded:
        # A port does not count its own, and a recorded packet has no number.
        flow_tracking_enabled = False

    protocol_selection = stream_data.get("protocol_selection", {}) or {}
    protocol_data = stream_data.get("protocol_data", {}) or {}
    l4_sel = (stream_data.get("L4") or protocol_selection.get("L4") or "").strip()

    # ---- register stream row (before sniffer) ----
    # NOTE: Stream is already registered in stream_tracker by launch_single_stream()
    # This is just to ensure it exists if called directly (defensive programming)
    #
    # v0.5.397 (audit stream-gen N1): atomic check-and-add. Pre-fix,
    # the separate find_stream_by_id + add_stream pair here had the
    # same M2-shape TOCTOU as launch_single_stream (fixed in v0.5.396):
    # a launcher's add_stream could land between our check and our
    # add, add_stream's internal dedup would then DELETE the launcher's
    # row (with future + frame_size) and re-insert our minimal one,
    # silently dropping the future so Stop button never resolved.
    # find_or_add_stream holds the lock across the whole cycle; if
    # a row exists we get it back UNMODIFIED (defensive registration
    # doesn't overwrite the launcher's fields).
    rx_thread = None
    _row, _created = stream_tracker.find_or_add_stream({
        "stream_id": stream_id,
        "interface": interface,
        "stream_name": stream_name,
        "stop_event": stop_event,
        "rx_thread": rx_thread,
        "rx_interface": rx_interface,
        "flow_tracking_enabled": flow_tracking_enabled,
    })

    # ---- Engine ----
    # As Start has answered it, and the receiver goes by it too.
    engine, not_dpdk = "scapy", None
    if _DPDK_AVAILABLE:
        try:
            engine, not_dpdk = engine_for(stream_data, interface)
        except Exception as e:
            not_dpdk = f"DPDK could not be checked: {e}"
    use_dpdk = engine == "dpdk"
    if not_dpdk:
        logging.info("[DPDK] Scapy sends '%s': %s", stream_name, not_dpdk)
        stream_tracker.mark_runtime_engine(
            interface, stream_id, runtime_engine="scapy", fallback_reason=not_dpdk)

    # ---- RX sniffer (if enabled) ----
    # This is the ONLY place where RX sniffer should be started (with proper selector)
    if flow_tracking_enabled and not getattr(_row.get("numbers"), "is_far", False):
        if is_interface_up(rx_interface):
            # Build a tolerant selector; enable DPDK hints only if TX
            # backend WILL actually be DPDK. v0.5.122: not when only the
            # opt-in `dpdk_enable` flag is set. A scapy-engine ICMP stream
            # with a stale dpdk_enable=true (left over from earlier UI
            # testing) would get the BPF clamped to UDP-only, and
            # never match any ICMP packets on the wire.
            rx_selector = _build_rx_selector_for_stream(
                stream_data,
                force_udp=use_dpdk,      # DPDK is UDP-only in your worker
                dpdk_hint=use_dpdk       # ignore VLAN in BPF + default ports
            )

            logging.info(f"[RX] Starting sniffer on '{rx_interface}' for stream '{stream_name}' (dpdk_hint={use_dpdk})")
            rx_thread = start_rx_counter(
                rx_interface, stream_name, stream_id, stream_tracker, stop_event,
                selector=rx_selector
            )
            
            # Update the stream_tracker entry with the rx_thread.
            # v0.5.397 (audit stream-gen N5): use set_stream_field so
            # the find + write happen under a single lock acquisition.
            # Pre-fix, this wrote to the dict returned by
            # find_stream_by_id AFTER the lock was released — if
            # remove_stream_by_id fired between, the write hit an
            # orphan dict and the sniffer thread reference was lost.
            if rx_thread:
                stream_tracker.set_stream_field(
                    interface, stream_id, "rx_thread", rx_thread,
                )
        else:
            logging.warning(f"[RX] RX interface '{rx_interface}' is DOWN, skipping RX sniffer")
            # Nothing to wait for at the end of the stream.
            stream_tracker.signal_rx_drained(stream_id)


    # ---- DPDK/tx_worker branch (if requested) ----
    try:
        if use_dpdk:
            logging.info("[DPDK] using tx_worker backend for '%s' on %s", stream_name, interface)
            stream_data["stream_id"] = stream_id  # ensure ID is set
            rc = _dpdk_backend.run_stream(stream_data, interface, stop_event, stream_tracker)
            
            # Broadcom ULP error (exit code 100), or tx_worker could not even
            # begin: Scapy sends the stream.
            if rc in (100, _NO_PROGRAM, _NO_LIBRARY):
                logging.warning("[DPDK] tx_worker can't send stream '%s' (exit code %s)", stream_name, rc)
                why = "DPDK can't start on this Broadcom card"
                if rc != 100:
                    why = str((stream_tracker.find_stream_by_id(interface, stream_id) or {})
                              .get("last_error") or f"tx_worker ended with {rc}").rstrip(".")
                
                # Check if interface is bound to DPDK - if so, Scapy won't work
                from utils.dpdk_bind_safety import held_by_dpdk
                is_bound_to_dpdk = held_by_dpdk(
                    _dpdk_backend._iface_to_bdf(interface) or "")
                
                if is_bound_to_dpdk:
                    logging.error("[DPDK] Interface '%s' is bound to DPDK (vfio-pci). Cannot fallback to Scapy.", interface)
                    logging.error("[DPDK] To use Scapy backend, please unbind the interface from DPDK first:")
                    logging.error("[DPDK]   Use 'Unbind Interface from DPDK' in the DPDK menu")
                    logging.error("[DPDK]   Or manually: /opt/OSTG/resources/dpdk/dpdk_bind.sh unbind <PCI_ADDRESS>")
                    stream_tracker.set_stream_field(
                        interface, stream_id, "last_error",
                        f"{why}, and Scapy can't use {interface} while DPDK has "
                        f"it. Give the card back to Linux to send with Scapy.")
                    reason = f"dpdk_rc={rc}_interface_bound"
                    on_stream_stopped(interface, stream_id, reason=reason)
                    return
                
                logging.warning("[DPDK] Automatically falling back to Scapy backend...")
                # Disable DPDK for this stream and continue with Scapy path
                # Remove DPDK flags to prevent retry
                if "protocol_selection" in stream_data:
                    stream_data["protocol_selection"]["dpdk_enable"] = False
                    stream_data["protocol_selection"]["use_dpdk"] = False
                stream_data["dpdk_enable"] = False
                stream_data["use_dpdk"] = False
                stream_data["engine"] = "scapy"
                # v0.2.77: mark the runtime fallback on the tracker so
                # the stats endpoint surfaces it back to the GUI. The
                # operator sees "Scapy (was DPDK: Broadcom ULP init
                # error)" in the Engine column instead of wondering
                # why throughput dropped.
                try:
                    stream_tracker.set_stream_field(
                        interface, stream_id, "last_error", None)
                    stream_tracker.mark_runtime_engine(
                        interface, stream_id,
                        runtime_engine="scapy",
                        fallback_reason=why if rc != 100 else (
                            "tx_worker hit Broadcom ULP initialization "
                            "error (rc=100); fell back to Scapy at runtime"
                        ),
                    )
                except Exception:
                    pass
                # Continue to Scapy path below
            elif rc != 0:
                logging.error("[DPDK] tx_worker failed for stream '%s' (id=%s) with exit code %d", stream_name, stream_id, rc)
                logging.error("[DPDK] Check server logs for detailed error messages")
                reason = f"dpdk_rc={rc}"
                on_stream_stopped(interface, stream_id, reason=reason)
                return
            else:
                # DPDK succeeded
                reason = "complete"
                on_stream_stopped(interface, stream_id, reason=reason)
                return
        elif not _DPDK_AVAILABLE:
            logging.debug("[DPDK] backend not available; falling back to Scapy.")
    except Exception as e:
        logging.warning("[DPDK] handoff failed (%s); falling back to Scapy path.", e)
        # v0.2.77: also mark this catch-all fallback so the stats
        # endpoint surfaces it. Any exception caught here means the
        # DPDK launcher tripped before completing handoff — operator
        # deserves to know without reading server logs.
        try:
            stream_tracker.mark_runtime_engine(
                interface, stream_id,
                runtime_engine="scapy",
                fallback_reason=f"DPDK handoff failed at runtime: {e}",
            )
        except Exception:
            pass

    together = _row.get("together")
    if together is not None:
        together.is_ready((interface, stream_id))
        together.wait(stop_event)

    # ---- Scapy needs a port that Linux has ----
    try:
        import subprocess
        missing = subprocess.run(["ip", "link", "show", interface], capture_output=True,
                                 text=True, timeout=2).returncode != 0
    except Exception as e:
        missing = False
        logging.debug(f"[Scapy] Interface check failed: {e}")
    if missing:
        why = (f"{interface} is not a port of this server any more, or DPDK has it. "
               f"Scapy can't send there.")
        logging.error("[Scapy] stream '%s': %s", stream_name, why)
        stream_tracker.set_stream_field(interface, stream_id, "last_error", why)
        on_stream_stopped(interface, stream_id, reason="error")
        return

    # ---- per-packet signature helper (Scapy only) ----
    # A packet that is left out or can't be sent gives its number back, or it
    # would look lost: each round begins with sent_numbers, see next_round().
    seq = sent_numbers = 0
    in_turn = None

    def next_frames(build, kinds, values):
        """The frames of a batch. Each has the next addresses and ports, and a
        size of its own. ``build(n, size)`` makes the packet with the nth ones,
        ``values(n)`` says them, and after ``kinds`` packets they begin again."""
        nonlocal seq, in_turn
        if in_turn is None:
            in_turn = FramesInTurn(
                build, kinds, lambda: next_frame_size(stream_data),
                frame_type in ("Random", "IMIX"), values,
                number=flow_tracking_enabled and (lambda pkt, n: bytes(_append_sig_with_seq(
                    pkt.copy(), stream_id, n, True, payload_pattern(stream_data)))),
                marks=[lambda n: _whole_mark(stream_id, n), lambda n: _short_mark(stream_id, n)],
                most=KEPT_PACKETS, clock=lambda: time.perf_counter())
        frames = in_turn.next(batch_size, seq, interval)
        if flow_tracking_enabled:
            seq += batch_size
        return frames

    def next_batch(build, kinds, values=None):
        """next_frames(), or None: they can't be built, and the stream ends."""
        try:
            return next_frames(build, kinds, values)
        except Exception as e:
            logging.error(f"[TX] The packets of '{stream_name}' can't be built: {e}")
            stream_tracker.set_stream_field(
                interface, stream_id, "last_error", f"The packets can't be built: {e}")
            on_stream_stopped(interface, stream_id, reason="error")
            return None

    def next_round():
        nonlocal seq
        seq = sent_numbers

    # ---- Rate / Duration ----
    # Normalize tx_rate from client format to server format
    tx_rate = stream_data.get("tx_rate", {}) or {}
    logging.info(f"[Rate Normalization] Received tx_rate: {tx_rate}")
    if isinstance(tx_rate, dict) and tx_rate.get("mode"):
        # Client sends: {"mode": "pps", "pps": 100} or {"mode": "bps", "bps": 1000000}, etc.
        mode = tx_rate.get("mode", "").lower()
        logging.info(f"[Rate Normalization] Mode: {mode}, pps value: {tx_rate.get('pps')}")
        if mode == "pps":
            # Convert to server format
            pps_value = tx_rate.get("pps", 0)
            if "stream_rate_control" not in stream_data:
                stream_data["stream_rate_control"] = {}
            stream_data["stream_rate_control"]["stream_rate_type"] = "Packets Per Second (PPS)"
            stream_data["stream_rate_control"]["stream_pps_rate"] = str(pps_value)
            stream_data["stream_pps_rate"] = str(pps_value)
            logging.info(f"[Rate Normalization] Set stream_pps_rate to {pps_value} in stream_rate_control and top-level")
        elif mode == "bps":
            if "stream_rate_control" not in stream_data:
                stream_data["stream_rate_control"] = {}
            # Determine if it's Mbps or bps based on value
            bps_value = tx_rate.get("bps", 0)
            if bps_value >= 1_000_000:
                stream_data["stream_rate_control"]["stream_rate_type"] = "Bit Rate (Mbps)"
                stream_data["stream_rate_control"]["stream_bit_rate"] = str(bps_value / 1_000_000)
            else:
                stream_data["stream_rate_control"]["stream_rate_type"] = "Bit Rate (bps)"
                stream_data["stream_rate_control"]["stream_bit_rate"] = str(bps_value)
        elif mode == "load":
            if "stream_rate_control" not in stream_data:
                stream_data["stream_rate_control"] = {}
            stream_data["stream_rate_control"]["stream_rate_type"] = "Load (%)"
            stream_data["stream_rate_control"]["stream_load_percentage"] = str(tx_rate.get("percent", 0))
        elif mode == "line":
            if "stream_rate_control" not in stream_data:
                stream_data["stream_rate_control"] = {}
            stream_data["stream_rate_control"]["stream_rate_type"] = "Line Rate"
    
    src_rc = stream_data.get("stream_rate_control", {}) or {}
    stream_rate_type = rate_type_name(
            src_rc.get("stream_rate_type")
            or stream_data.get("stream_rate_type")
            or stream_data.get("protocol_selection", {}).get("stream_rate_type")
            or ("Packets Per Second (PPS)")
    )

    # Normalize duration from tx_duration or legacy fields
    tx_duration = stream_data.get("tx_duration", {}) or {}
    if tx_duration.get("mode"):
        duration_mode = tx_duration.get("mode")
        duration_seconds = int(tx_duration.get("seconds") or 0) if duration_mode == "Seconds" else None
    else:
        duration_mode = stream_data.get("stream_duration_mode", "Continuous")
        duration_seconds = int(stream_data.get("stream_duration_seconds") or 0) if duration_mode == "Seconds" else None

    # v0.5.265 (audit stream-gen F8): a `Seconds` mode with
    # duration_seconds <= 0 still sent exactly one batch before
    # stopping because the elapsed-time check sits at the END of the
    # TX loop body. The operator asked for zero duration and got a
    # burst of `batch_size` packets. Promote to Continuous with a
    # warning so the misconfiguration is visible instead of silent.
    if duration_mode == "Seconds" and (duration_seconds is None or duration_seconds <= 0):
        logging.warning(
            f"[Duration] stream_id={stream_id} — duration_mode=Seconds with "
            f"seconds={duration_seconds!r} (invalid). Falling back to "
            f"Continuous mode; use Stop to end the stream. Fix the stream "
            f"config to specify a positive duration."
        )
        duration_mode = "Continuous"
        duration_seconds = None

    if str(stream_rate_type).strip().lower() == "line rate":
        requested = int(stream_data.get("batch_size", 512) or 512)
        cap = int(stream_data.get("batch_size_cap", 256) or 256)  # safe default
        batch_size = max(64, min(requested, cap))
        interval = 0.000001
        logging.info(f"[Rate] line_rate interval={interval:.6f}, batch_size={batch_size} (requested={requested}, cap={cap})")
    else:
        interval, batch_size = calculate_interval(stream_rate_type, stream_data)
        if interval > 0 and not recorded:       # a recording has a speed of its own
            stream_tracker.set_stream_field(
                interface, stream_id, "rate_wanted", batch_size / interval)


    # Use perf_counter for better timing precision (monotonic, higher resolution)
    start_time = time.perf_counter()

    def _maybe_stop_on_max():
        if max_packets and stream_tracker.get_tx_count_by_id(interface, stream_id) >= max_packets:
            stop_event.set()
            on_stream_stopped(interface, stream_id, reason="max_packets")
            return True
        return False

    # v0.5.380 (audit stream-gen T2): bounded-max overshoot fix.
    # Pre-fix, `_maybe_stop_on_max` fired AFTER the batch had
    # already been committed to the tracker. With batch=200 and
    # max=1000, a stream at tx_count=900 would send the full 200-
    # packet batch → tx_count=1100 → check trips → stop. The
    # operator asked for 1000 packets and got up to 1000+batch_size
    # (up to 20,000 in line-rate mode with batch_size=20000).
    # Fix: clamp the batch's `to_send` list to
    # `max_packets - current_tx_count` BEFORE sending. All four
    # engine branches (RoCEv2 / UEC / RoCE / generic Scapy) call
    # this helper to trim their per-iteration send list.
    def _clamp_to_max(pkt_list):
        if not max_packets or not pkt_list:
            return pkt_list
        _current = stream_tracker.get_tx_count_by_id(interface, stream_id)
        _remaining = max_packets - _current
        if _remaining <= 0:
            return []
        if _remaining < len(pkt_list):
            return pkt_list[:_remaining]
        return pkt_list

    # v0.5.428 (streams bug 6): Seconds-mode tail overshoot fix.
    # Pre-fix, the Generic and UEC loops slept to next_batch_time and
    # sent with no deadline check (duration was only checked AFTER the
    # send), so 100 pps x 30 s (batch 25 / 0.25 s) sent 121 batches =
    # 3025. In every loop, a batch that started before the deadline was
    # sent whole, so a duration that isn't a multiple of the interval
    # (40 pps -> 0.625 s) overshot too. Fix, mirroring the T2 clamp:
    # re-check the deadline after the sleep and before the send
    # (`_duration_expired`), and cap the main stream's packets at
    # round(pps * duration) (`_clamp_to_duration`). pps here is
    # batch_size / interval, which is what calculate_interval derived
    # them from. Line Rate has no pps target, so it is deadline-only.
    # Continuous mode and max_packets are untouched.
    _duration_budget = None
    if (duration_mode == "Seconds" and duration_seconds
            and str(stream_rate_type).strip().lower() != "line rate"
            and interval > 0 and batch_size > 0):
        _duration_budget = int(round(batch_size / interval * duration_seconds))
    _duration_sent = 0

    def _duration_expired():
        return (duration_mode == "Seconds"
                and time.perf_counter() - start_time >= duration_seconds)

    def _clamp_to_duration(pkt_list):
        if _duration_budget is None or not pkt_list:
            return pkt_list
        _remaining = _duration_budget - _duration_sent
        if _remaining <= 0:
            return []
        if _remaining < len(pkt_list):
            return pkt_list[:_remaining]
        return pkt_list

    def _count_duration_sent(n):
        nonlocal _duration_sent
        _duration_sent += n

    waits_for_receiver = True

    def _wait_for_receiver():
        """The senders and the receivers share one processor. When its receiver
        falls behind, a stream sends less instead of losing packets there.
        True: it has waited."""
        nonlocal waits_for_receiver
        row = stream_tracker.find_stream_by_id(interface, stream_id) or {}
        numbers, waited = row.get("numbers"), False
        if not numbers or not waits_for_receiver:
            return waited
        give_up_at = time.monotonic() + _WAIT_FOR_RECEIVER_S
        while numbers.behind() > _RECEIVER_BEHIND_S and not stop_event.wait(.02):
            waited = True
            row["held_back"] = time.monotonic()
            if time.monotonic() > give_up_at:
                # It is busy with packets of others: that does not get better.
                waits_for_receiver = False
                logging.warning(
                    f"[RX] The receiver of '{stream_name}' does not keep up. "
                    f"The DPDK receiver is faster.")
                break
        return waited

    line = None
    trouble = ""        # why frames did not go out, as last told

    def _send_failed(kind, error):
        nonlocal trouble
        why = _why_not_sent(error, interface)
        if why != trouble:
            trouble = why
            logging.warning(f"[{kind}] send failed for '{stream_name}': {error}. {why}")
            stream_tracker.set_stream_field(interface, stream_id, "last_error", why)

    def _send_batch(to_send):
        nonlocal sent_numbers, line, trouble
        if _wait_for_receiver() and (stop_event.is_set() or _duration_expired()):
            return
        to_send = _Batch(to_send, stop_event)
        try:
            # batch_size is 0 for a rate of 0.
            if to_send:
                line = line or tx_line(interface)
                if line:
                    to_send.send(line)
                else:
                    sendp(to_send, iface=interface, verbose=False)
                    if not to_send.stopped:
                        to_send.sent = len(to_send)
        except OSError:
            line = None     # the port can be another one when it is back
            raise
        finally:
            if flow_tracking_enabled:
                sent_numbers += to_send.sent
            stream_tracker.update_tx_by_id(interface, stream_id, count=to_send.sent)
            _count_duration_sent(to_send.sent)
        # The port is back. Of frames of several sizes the large ones still fail.
        if trouble and to_send.sent and "MTU" not in trouble:
            trouble = ""
            stream_tracker.set_stream_field(interface, stream_id, "last_error", "")

    # v0.5.428 (streams bug 6, review follow-up): the Generic and UEC
    # loops schedule the next batch one interval after the previous
    # batch actually STARTED, so every late sleep wake-up pushes the
    # rest of the schedule back. With the deadline check before the
    # send, once that lateness adds up to more than one interval the
    # last batch due before the deadline starts after it and is dropped
    # (1000 pps x 600 s with 100 us late wakes sent 599800). In a
    # Seconds run with a pps budget, keep a fixed schedule from
    # start_time instead (batch k due at start_time + k * interval),
    # as RoCEv2 and ARP already do; the deadline check and the budget
    # cap still bound the run. Continuous / max_packets / Line Rate
    # keep their relative spacing (no catch-up burst after a stall).
    def _next_batch_due(prev_due, batch_start):
        if _duration_budget is not None:
            return prev_due + interval
        # A thread wakes up a little late each time, more with many streams. It
        # makes up for that, but not for a stall.
        return (prev_due if batch_start - prev_due < interval else batch_start) + interval

    # ---- A PCAP file, and nothing else ----
    if recorded:
        try:
            why = pcap.replay(
                pcap.load(recorded, interface), recorded,
                lambda frames: _send_batch(_clamp_to_max(frames)), stop_event,
                lambda: _duration_expired() or _maybe_stop_on_max())
        except ValueError as e:
            why = e
        if why:
            stream_tracker.set_stream_field(
                interface, stream_id, "last_error", f"Not all frames were sent: {why}")
        on_stream_stopped(interface, stream_id, reason="error" if why else "complete")
        return

    # ---- RoCEv2 + ibperf ----
    if l4_sel == "RoCEv2" and stream_data.get("use_ibperf", False):
        # v0.5.355 (audit rdma-ibperf-tracker-leak): pre-fix, this
        # branch called start_ibperf_server and returned WITHOUT
        # touching the tracker, wiring stop_event, or reacting to
        # the shim's returned status. Effects:
        #   1. The tracker row added at the top of this function
        #      stayed marked "running" forever; a subsequent Stop
        #      couldn't reach the perftest job (nothing polled the
        #      stop_event) and a restart of the same stream added a
        #      duplicate row.
        #   2. Any RX sniffer / flow tracker registered up-thread
        #      leaked for the process lifetime.
        #   3. A failed start (e.g. perftest binary missing, port
        #      busy) was silently ignored — the tracker row said
        #      "running" but no daemon existed.
        # Fix: use the same `register_perftest_with_tracker` helper
        # the RDMA-engine path uses (v0.5.141). It wires stop_event
        # to `stop_perftest(job_id)` via a poll thread and clears
        # the tracker row when the perftest job's `finished_at`
        # populates. Also react to shim status so a start failure
        # marks the stream stopped instead of leaking.
        _shim_result = start_ibperf_server(stream_data, stop_event) or {}
        if str(_shim_result.get("status", "")).lower() != "started":
            logging.error(
                f"[RoCEv2/ibperf] start_ibperf_server did not report "
                f"status=started (got {_shim_result!r}). Marking stream "
                f"stopped so the tracker row doesn't linger."
            )
            on_stream_stopped(interface, stream_id, reason="error")
            return
        try:
            from utils.rdma_stream_engine import register_perftest_with_tracker
            register_perftest_with_tracker(
                tracker=stream_tracker,
                stream_id=stream_id,
                job_id=_shim_result["job_id"],
                interface=interface,
                stream_name=stream_data.get("name") or "rocev2-ibperf",
                test="write_bw",
                msg_size=32 * 1024,
                stop_event=stop_event,
                peer_addr=stream_data.get("dst_ip"),
                rx_interface=stream_data.get("rx_interface"),
                note="RoCEv2 + ibperf legacy shim",
            )
        except Exception as _reg_exc:
            # If tracker wiring blows up we still don't want to
            # leave the row lingering — mark stopped and let the
            # operator retry.
            logging.error(
                f"[RoCEv2/ibperf] register_perftest_with_tracker "
                f"failed: {_reg_exc}. Stopping the shim's job so it "
                f"doesn't outlive the tracker row."
            )
            try:
                from utils.rdma_perf import stop_perftest
                stop_perftest(_shim_result["job_id"])
            except Exception:
                pass
            on_stream_stopped(interface, stream_id, reason="error")
        return

    # ---- RoCEv2 ----
    if l4_sel == "RoCEv2":
        # Get packet config with increment lists (for GID, QP, MAC, IP increments)
        try:
            pkt_cfg = get_packet_config(stream_data)
        except Exception as e:
            logging.error(f"[RoCEv2] get_packet_config() error: {e}")
            on_stream_stopped(interface, stream_id, reason="error")
            return

        logging.info("[RoCEv2] TX loop enter")
        # Use precise timing: track target time instead of fixed sleep
        next_batch_time = start_time

        def build(n, size):
            return _apply_frame_size(
                generate_rocev2_packet(stream_data, pkt_cfg=pkt_cfg, index=n)[0], stream_data, size)

        def values(n):
            return rocev2_values(stream_data, pkt_cfg, n)
        kinds = _different(*pkt_cfg.values())

        while not stop_event.is_set():
            next_round()

            to_send = next_batch(build, kinds, values)
            if to_send is None:
                return
            try:

                # v0.5.380 (audit stream-gen T2): clamp to
                # max_packets-remaining before the sendp so the
                # bounded stream doesn't overshoot by up to
                # `batch_size`. Was a post-hoc check.
                to_send = _clamp_to_max(to_send)
                # v0.5.428 (streams bug 6): Seconds-mode budget.
                to_send = _clamp_to_duration(to_send)

                _send_batch(to_send)
            except Exception as e:
                _send_failed("RoCEv2", e)

            if _maybe_stop_on_max():
                return
            
            # Precise timing: calculate when next batch should be sent
            if interval > 0:
                next_batch_time += interval
                current_time = time.perf_counter()
                sleep_time = next_batch_time - current_time
                if sleep_time > 0:
                    # Only sleep if we're ahead of schedule
                    time.sleep(sleep_time)
                # If we're behind schedule, continue immediately (don't sleep negative time)
            
            if duration_mode == "Seconds" and time.perf_counter() - start_time >= duration_seconds:
                stop_event.set()
                break

        on_stream_stopped(interface, stream_id, reason="complete")
        return

    # ---- UEC ----
    if l4_sel == "UEC":
        # Get packet config with increment lists (for MAC, IP, GID increments)
        try:
            pkt_cfg = get_packet_config(stream_data)
        except Exception as e:
            logging.error(f"[UEC] get_packet_config() error: {e}")
            on_stream_stopped(interface, stream_id, reason="error")
            return

        mac = protocol_data.get("mac", {}) or {}
        src_mac_default = mac.get("mac_source_address") or stream_data.get("mac_source_address")
        dst_mac_default = mac.get("mac_destination_address") or stream_data.get("mac_destination_address")

        if not src_mac_default or not dst_mac_default:
            logging.error("[UEC] missing MAC addresses (src/dst). Check protocol_data.mac.* fields.")
            on_stream_stopped(interface, stream_id, reason="error")
            return

        uec = stream_data.get("uec", {}) or protocol_data.get("uec", {}) or {}
        qp_start = int(uec.get("qp_start", 1000))
        qp_end   = int(uec.get("qp_end", qp_start))
        pasid_start = int(uec.get("pasid_start", 5000))
        pasid_end   = int(uec.get("pasid_end", pasid_start))
        enable_spray = bool(uec.get("enable_spray", False))
        
        # Build QP and PASID ranges/lists
        if enable_spray:
            qp_range = list(range(qp_start, qp_end + 1))
            pasid_range = list(range(pasid_start, pasid_end + 1))
            if not qp_range:
                qp_range = [qp_start]
            if not pasid_range:
                pasid_range = [pasid_start]
        else:
            # Fixed values when spray is disabled
            qp_range = [qp_start]
            pasid_range = [pasid_start]

        def build(n, size):
            one = _the_nth(pkt_cfg, n)
            return _apply_frame_size(generate_uec_rocev2_packet(
                one["src_mac"], one["dst_mac"], qp_range[n % len(qp_range)],
                pasid_range[n % len(pasid_range)], stream_data, src_ip=one["src_ip"],
                dst_ip=one["dst_ip"], src_ipv6=one["src_ipv6"], dst_ipv6=one["dst_ipv6"],
                vlan_id=one["vlan_id"]), stream_data, size)

        def values(n):
            return {**_the_nth(pkt_cfg, n), "payload": uec_payload(
                qp_range[n % len(qp_range)], pasid_range[n % len(pasid_range)], stream_data)}
        kinds = _different(*pkt_cfg.values(), qp_range, pasid_range)

        logging.info(f"[UEC] TX loop enter - QP range: {qp_start}-{qp_end}, PASID range: {pasid_start}-{pasid_end}, Spray: {enable_spray}")
        # Use precise timing: track target time instead of fixed sleep
        # Initialize next_batch_time to start_time so first batch is sent immediately
        next_batch_time = start_time
        
        while not stop_event.is_set():
            # Wait until it's time to start the next batch
            if interval > 0:
                current_time = time.perf_counter()
                sleep_time = next_batch_time - current_time
                if sleep_time > 0:
                    time.sleep(sleep_time)
                # If we're behind schedule, don't reset - just continue immediately
                # This maintains the correct interval spacing even if we fall behind

            # v0.5.428 (streams bug 6): deadline re-check after the
            # sleep, before sending (was only checked after the send).
            if _duration_expired():
                stop_event.set()
                break

            # Record batch start time for accurate interval calculation
            batch_start_time = time.perf_counter()
            
            next_round()

            to_send = next_batch(build, kinds, values)
            if to_send is None:
                return
            try:

                # v0.5.380 (audit stream-gen T2): clamp to
                # max_packets-remaining so bounded UEC streams
                # don't overshoot.
                to_send = _clamp_to_max(to_send)
                # v0.5.428 (streams bug 6): Seconds-mode budget.
                to_send = _clamp_to_duration(to_send)

                _send_batch(to_send)
            except Exception as e:
                _send_failed("UEC", e)

            if _maybe_stop_on_max():
                return
            
            # Update next_batch_time for the next batch (after sending this one)
            # The interval is the time between batch starts, so we add it to the time when this batch started
            if interval > 0:
                next_batch_time = _next_batch_due(next_batch_time, batch_start_time)
            
            if duration_mode == "Seconds" and time.perf_counter() - start_time >= duration_seconds:
                stop_event.set()
                break

        on_stream_stopped(interface, stream_id, reason="complete")
        return

    # ---- ARP (L3) ----
    if (stream_data.get("L3") or protocol_selection.get("L3") or "").strip() == "ARP":
        def build(_n, size):
            return _apply_frame_size(generate_arp_packet(stream_data), stream_data, size)

        logging.info("[ARP] TX loop enter")
        # Use precise timing: track target time instead of fixed sleep
        next_batch_time = start_time
        
        while not stop_event.is_set():
            next_round()

            to_send = next_batch(build, 1)
            if to_send is None:
                return
            try:
                # v0.5.380 (audit stream-gen T2): clamp to
                # max_packets-remaining so bounded ARP streams
                # don't overshoot.
                to_send = _clamp_to_max(to_send)
                # v0.5.428 (streams bug 6): Seconds-mode budget.
                to_send = _clamp_to_duration(to_send)
                _send_batch(to_send)
            except Exception as e:
                _send_failed("ARP", e)

            if _maybe_stop_on_max():
                return
            
            # Precise timing: calculate when next batch should be sent
            if interval > 0:
                next_batch_time += interval
                current_time = time.perf_counter()
                sleep_time = next_batch_time - current_time
                if sleep_time > 0:
                    # Only sleep if we're ahead of schedule
                    time.sleep(sleep_time)
                # If we're behind schedule, continue immediately (don't sleep negative time)

            if duration_mode == "Seconds" and time.perf_counter() - start_time >= duration_seconds:
                stop_event.set()
                break

        on_stream_stopped(interface, stream_id, reason="complete")
        return

    # ---- Generic ----
    try:
        pkt_cfg = get_packet_config(stream_data)
    except Exception as e:
        logging.error(f"[Generic] get_packet_config() error: {e}")
        on_stream_stopped(interface, stream_id, reason="error")
        return

    logging.info("[Generic] TX loop enter")

    # v0.4.3 TX-VLAN diagnostic — build a SAMPLE packet (one-shot, not
    # in the hot path), check whether Dot1Q is present + whether the
    # iface has tx-vlan-offload that might strip it. Logs at most 2
    # lines per stream startup.
    try:
        _sample = build_generic_packet(
            stream_data, pkt_cfg,
            vlan_id=(pkt_cfg["vlan_ids"][0] if pkt_cfg.get("vlan_ids") else None),
            src_mac=pkt_cfg["mac_src_list"][0] if pkt_cfg.get("mac_src_list") else None,
            dst_mac=pkt_cfg["mac_dst_list"][0] if pkt_cfg.get("mac_dst_list") else None,
            src_ip=pkt_cfg["ipv4_src_list"][0] if pkt_cfg.get("ipv4_src_list") else None,
            dst_ip=pkt_cfg["ipv4_dst_list"][0] if pkt_cfg.get("ipv4_dst_list") else None,
        )
        _diagnose_tx_vlan(
            interface, _sample,
            pkt_cfg["vlan_ids"][0] if pkt_cfg.get("vlan_ids") else None,
        )
    except Exception as e:
        logging.debug(f"[TX-VLAN] diagnostic skipped: {e}")

    def build(n, size):
        return build_generic_packet(stream_data, pkt_cfg, **_the_nth(pkt_cfg, n), size=size)

    def values(n):
        return _the_nth(pkt_cfg, n)
    kinds, batches = _different(*pkt_cfg.values()), 0

    # Use precise timing: track target time instead of fixed sleep
    # This compensates for overhead and improves rate accuracy
    # The interval is the time between when one batch STARTS and when the next batch STARTS
    # Initialize next_batch_time to start_time so first batch is sent immediately
    next_batch_time = start_time
    
    while not stop_event.is_set():
        # Wait until it's time to start the next batch
        if interval > 0:
            current_time = time.perf_counter()
            sleep_time = next_batch_time - current_time
            if sleep_time > 0:
                # Sleep until it's time to start the batch
                time.sleep(sleep_time)
            # If we're behind schedule, don't reset - just continue immediately
            # This maintains the correct interval spacing even if we fall behind
            # The next_batch_time will be updated after sending to maintain spacing

        # v0.5.428 (streams bug 6): deadline re-check after the sleep,
        # before sending (was only checked after the send, so the batch
        # due exactly at the deadline went out: 3025 for 100 pps x 30 s).
        if _duration_expired():
            stop_event.set()
            break

        # Record when this batch actually starts (after any sleep)
        batch_start_time = time.perf_counter()
        
        next_round()

        to_send = next_batch(build, kinds, values)
        if to_send is None:
            return

        try:
            # v0.5.380 (audit stream-gen T2): clamp to
            # max_packets-remaining so bounded generic streams
            # don't overshoot by up to `batch_size` at the tail.
            to_send = _clamp_to_max(to_send)
            # v0.5.428 (streams bug 6): Seconds-mode budget.
            to_send = _clamp_to_duration(to_send)
            _send_batch(to_send)
        except Exception as e:
            _send_failed("Generic", e)

        if _maybe_stop_on_max():
            return
        
        # Update next_batch_time for the next batch (after sending this one)
        # The interval is the time between batch starts, so we add it to the time when this batch started
        if interval > 0:
            batch_end_time = time.perf_counter()
            batch_duration = batch_end_time - batch_start_time
            next_batch_time = _next_batch_due(next_batch_time, batch_start_time)
            
            # Log timing info for debugging (only occasionally to avoid spam)
            if batches % 100 == 0:
                logging.info(f"[Rate Timing] Batch {batches}: duration={batch_duration*1000:.2f}ms, target_interval={interval*1000:.2f}ms")
                if batch_duration > interval:
                    logging.warning(f"[Rate Timing] Batch took {batch_duration*1000:.2f}ms which is LONGER than interval {interval*1000:.2f}ms - rate will be lower than target!")
                # Calculate effective rate
                if batch_duration > 0:
                    effective_pps = batch_size / batch_duration
                    logging.info(f"[Rate Timing] Effective rate for this batch: {effective_pps:.1f} pps (target: {batch_size/interval:.1f} pps)")

        batches += 1

        if duration_mode == "Seconds" and time.perf_counter() - start_time >= duration_seconds:
            stop_event.set()
            break

    on_stream_stopped(interface, stream_id, reason="complete")