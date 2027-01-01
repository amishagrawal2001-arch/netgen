#statistics_section.py#

from PyQt5.QtWidgets import QTableWidget, QTableWidgetItem, QVBoxLayout, QHBoxLayout, QPushButton, QGroupBox, QLabel, QTabWidget, QWidget, QSizePolicy, QLineEdit
from PyQt5.QtGui import QColor, QFont, QPainter, QPen, QBrush, QFontMetrics
from PyQt5.QtCore import Qt, QThread, pyqtSignal, QPointF
import requests
import logging
import time as _time
from collections import deque
from concurrent.futures import ThreadPoolExecutor

from widgets.empty_state_overlay import EmptyStateOverlay

# v0.2.99: shared sort-state helper. The stream-stats table has
# setSortingEnabled(True) but the periodic refresh rebuilds via
# setRowCount(0) + per-row setItem, which Qt would re-sort on EVERY
# setItem call (the same scramble v0.2.92 fixed for Devices tables).
# Capture before the rebuild, restore after.
from utils.table_sort_state import capture_sort_state, restore_sort_state
from traffic_client.stream_logic import find_port_key
from utils import udp_ports
from utils.card_counts import explain
from utils.far_rx import elsewhere
from utils.stream_ports import counted_elsewhere, on_other_server, rx_of, split_port, why_no_loss

logger = logging.getLogger(__name__)


def latency_tip(lat):
    """The help text of a latency: what lies behind the one number shown."""
    def us(key):
        value = lat.get(key)
        return f"{value:.2f} µs" if isinstance(value, (int, float)) else "—"
    lines = [f"Latency of the last {lat.get('window_samples') or 0:,} packets, one way:",
             f"  lowest   {us('min_us')}",
             f"  average  {us('avg_us')}",
             f"  p50      {us('p50_us')}  (shown here: half of them are faster)"]
    if isinstance(lat.get("p95_us"), (int, float)):      # not from old servers
        lines.append(f"  p95      {us('p95_us')}")
    lines += [f"  p99      {us('p99_us')}", f"  highest  {us('max_us')}",
              "", f"Measured so far: {lat.get('samples_decoded') or 0:,} packets."]
    if lat.get("samples_skipped"):
        lines.append(f"{lat['samples_skipped']:,} other packets came without a time.")
    if lat.get("samples_impossible_latency"):
        lines.append(f"{lat['samples_impossible_latency']:,} packets had a time that can't be: "
                     "are the clocks set?")
    return "\n".join(lines)


# v0.5.374 (audit stream-stats-string-sort): numeric-aware
# QTableWidgetItem subclass. Pre-fix the stream-stats table had
# setSortingEnabled(True) but cells held format_number ("1,234,567")
# / format_rate ("1.50 Gbps") as raw text. Qt's default sort is
# text-lexicographic, so "9,000" placed above "1,000,000" and
# "999.00 Mbps" above "1.50 Gbps" — an operator sorting by TX
# rate to find the biggest talker saw the smallest.
#
# Attach the raw numeric via `setData(Qt.UserRole, value)`; this
# subclass's `__lt__` compares those numerics when both cells
# have them, falling back to string compare when they don't
# (empty rows, "N/A", "—" placeholders).
class NumericSortItem(QTableWidgetItem):
    def __lt__(self, other):
        try:
            _self_v = self.data(Qt.UserRole)
            _other_v = other.data(Qt.UserRole)
        except Exception:
            _self_v = None
            _other_v = None
        if _self_v is not None and _other_v is not None:
            try:
                return float(_self_v) < float(_other_v)
            except (TypeError, ValueError):
                pass
        # Fallback: default text compare so mixed-content columns
        # (numeric + "N/A") still order consistently.
        return super().__lt__(other)


def _make_numeric_item(display, value):
    """Convenience: build a NumericSortItem with display text and
    the underlying numeric that drives sort order. `value` may be
    None (for "N/A" cells) — the item then sorts by text."""
    _it = NumericSortItem(display)
    if value is not None:
        try:
            _it.setData(Qt.UserRole, float(value))
        except (TypeError, ValueError):
            pass
    _it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
    return _it


# v0.5.144: iface-level packet-loss helper.
#
# Why this exists (and why v0.5.139's per-stream rx_count aggregation
# was wrong): when a stream is blasted at line rate, the RX-engine
# sniffer (scapy / DPDK rx_worker / etc.) drops a large fraction of
# what actually arrives on the wire. So `stream.rx_count` reports
# ~5M while the iface PHY counter shows ~820M actually received.
# v0.5.139 fed `stream.rx_count` into the iface's `rx_for_loss`,
# producing the operator-reported "99.37% loss" on a link that was
# really losing ~1%.
#
# The fix: ground-truth iface loss on the iface PHY counters that
# v0.5.135 already populates in /api/interfaces (interface.tx,
# interface.rx — these are `tx_packets_phy` / `rx_packets_phy` from
# ethtool -S when the NIC is Mellanox). Pair the two halves of a
# back-to-back link via the streams that traverse them, and display
# the SAME pair_loss number on both halves.
def compute_iface_pair_loss(own_phy_tx, own_phy_rx, peer_phy_tx, peer_phy_rx):
    """Pure helper: given the iface's own PHY counters and its peer's,
    return (lost, loss_pct).

    Args:
      own_phy_tx, own_phy_rx: this iface's PHY TX/RX counts.
      peer_phy_tx, peer_phy_rx: the peer iface's PHY TX/RX counts.
        For a loopback (no peer), pass own_phy_tx / own_phy_rx as the
        peer values too.

    Returns:
      (lost, loss_pct). `loss_pct` is in 0..100 and 0.0 when there's
      no TX activity to measure against. Negative diffs clamp to 0 —
      the wire can't deliver more than was sent; any "excess RX" is
      noise (CRC frames the PHY counter also bins).
    """
    pair_tx = max(int(own_phy_tx or 0), int(peer_phy_tx or 0))
    pair_rx = max(int(own_phy_rx or 0), int(peer_phy_rx or 0))
    lost = max(0, pair_tx - pair_rx)
    if pair_tx <= 0:
        return 0, 0.0
    loss_pct = (lost / pair_tx) * 100.0
    return lost, loss_pct


# RDMA sends to an address, not to a port that is known here.
RDMA_PEER = "the peer of an RDMA test"


def link_ports(statistics, tx_iface, rx_iface):
    """A stream goes from the one port to the other."""
    for iface, peer in ((tx_iface, rx_iface), (rx_iface, tx_iface)):
        if iface in statistics:
            statistics[iface]["peer_ifaces"].add(peer)
    if tx_iface in statistics:
        statistics[tx_iface]["sends_to"].add(rx_iface)


def linked_ports(iface, peers_of):
    """This port and all that streams connect it with, also over others."""
    found, todo = set(), [iface]
    while todo:
        port = todo.pop()
        if port not in found:
            found.add(port)
            todo.extend(peers_of(port))
    return found


class StreamLoss:
    """Loss % of one run of a stream, from what the server says at each look.

    The packets are numbered, so the server knows how many are missing. That is
    exact at any time, see numbers().

    An older server does not say it, and nobody knows it for a DPDK receiver.
    Then there are only two counts, and they are not of the same moment: the
    receiver counts a packet up to half a second after it was sent, the sender
    counts a batch when all of it is sent, and a DPDK worker says its count
    once a second. So one look only tells how much is lost at the least and at
    the most. The smallest "most" of the last looks is close: at one of them
    little was on its way.
    """
    ON_WAY = 0.6        # seconds: the half second and a little more
    WORKER = 1.2        # seconds: that old can the count of a DPDK worker be
    FAR = 1.5           # seconds: and that of a receiver on another server
    BATCH = 0.2         # seconds: and that of another sender, two batches
    OLD_BATCH = 1.0     # seconds: a server that numbers no packets sends such ones
    COPY = 2.1          # seconds: and the server's copy of the sender's count
    LOOKS = 4           # about 8 seconds: the server counts every 2 seconds
    NOT_YET = None, True, "Known a few seconds after the start."

    def __init__(self, run=None):
        self.run = run          # started_at of the server
        self.asked_at = self.tx = self.rx = 0
        self.looks = []         # the last ones: tx, rx, rate, ..., see _running()
        self.silent = False     # nothing is received now
        self.sure = deque(maxlen=30)    # lost for sure, at the last 30 s
        self.least = 0
        self.rate = 0.0         # the highest one of the last looks
        self.value = self.NOT_YET
        self.too_slow = False   # packets came that the receiver has not seen
        self.left_out = None    # so many since the start, None: not known
        self.lost = 0           # packets that were not received for sure
        self.low = None         # at least so many % are lost, when that is known

    @staticmethod
    def numbers(stream, start=None):
        """(how many were sent up to the last one that came, how many of them
        are missing), or None. ``start``: the same at Clear Stats, or False
        when it is not known."""
        sent, missing = stream.get("seq_expected"), stream.get("seq_missing")
        if sent is None or missing is None or start is False:
            return None
        sent -= (start or (0, 0))[0]
        missing -= (start or (0, 0))[1]
        return (sent, min(sent, max(0, missing))) if sent > 0 else None

    @staticmethod
    def at_once(stream, start=None):
        """(how many were sent when the receiver counted, how many of them had
        not come, by so many that can be wrong), or None. ``start``: as for
        numbers()."""
        said = stream.get("at_once")
        if not said or start is False:
            return None
        sent, came, unsure = said
        before = start or (0, 0, 0)
        sent, missing, unsure = sent - before[0], sent - came - before[1], unsure + before[2]
        return (sent, missing, unsure) if sent > unsure else None

    def read(self, stream, tx, rx, missing=None, ahead=0, start=None, at_click=None):
        """(loss in %, or None while it is not known; False when it may also
        be less; a text about it). ``tx`` and ``rx``: since the start or since
        Clear Stats. ``missing``: tx - rx, and what may be lost since then.
        ``ahead``: see ahead_at_click(). ``start``: see numbers(), ``at_click``:
        the same for at_once()."""
        asked_at = stream.get("_asked_at", 0)
        if asked_at < self.asked_at:    # the late answer of the slower poll
            return self._said() if stream.get("started_at") == self.run else self.NOT_YET
        if stream.get("started_at") != self.run or tx < self.tx:
            self.__init__(stream.get("started_at"))
        running = str(stream.get("status") or "running").lower() == "running"
        missing = tx - rx if missing is None else missing
        if not running and rx < self.rx:
            # An older server forgets the count of a DPDK receiver at the end.
            self.value = self.value[:2] + (
                "This is from while the stream ran: the server does not have "
                "the count of its receiver any more.",)
        elif running and tx > 0 and stream.get("all_sent") and not self.numbers(stream, start):
            share, _sure, text = self._ended(tx, tx - rx, missing, ahead)
            sure, both = not share, self.at_once(stream, at_click)
            if both and self._about(*both)[0] < share:
                share, sure, text = self._about(*both)      # rx is seconds old here
            self.value = share, sure, text + (
                "\nAll is sent. The last ones may still be counted." if share else "")
        elif running and tx > 0:
            numbers = self.numbers(stream, start)
            self.value = self._running(tx, rx, missing, ahead, stream, numbers)
            both = self.at_once(stream, at_click)
            if numbers and not self.silent:
                self.value = self._exact(*numbers)
            elif both and not self.silent:
                self.value = self._about(*both)
                self.least = max(0, both[1] - both[2])
        elif tx > 0:
            self.value = self._ended(tx, tx - rx, missing, ahead)
            self.lost = 0 if ahead else max(0, missing)
        self.asked_at, self.tx, self.rx = asked_at, tx, max(rx, self.rx)
        self.too_slow = bool(stream.get("rx_too_slow"))
        self.left_out = stream.get("rx_left_out")
        if running:
            self.lost = self.least
        self.faster = ("A lower rate or longer frames help."
                       if stream.get("rx_engine") == "dpdk" else
                       "The DPDK receiver is faster.")
        return self._said()

    def _said(self):
        share, _sure, text = self.value
        self.low = None
        if not self.too_slow or not share:
            return self.value
        if self.left_out is None or not self.tx:    # an older server
            return share, False, (
                f"{text}\nFewer may be lost: the receiver of netgen was too slow for "
                f"some\npackets that came. {self.faster}")
        # Those that it left out can be of other streams too, so more than
        # this can be lost, but not less.
        self.low = min(share, max(0, self.lost - self.left_out) * 100.0 / self.tx)
        return share, False, (
            f"{text}\nFewer may be lost: the receiver of netgen was too slow for\n"
            f"{self.left_out:,} packets that came. {self.faster}")

    @classmethod
    def on_way(cls, stream, rate):
        """So many packets can be on their way when the receiver is read."""
        age = (cls.WORKER if stream.get("rx_engine") == "dpdk" else 0) + (
            cls.FAR if elsewhere(stream.get("rx_interface")) else 0)
        return rate * (cls.ON_WAY + age) + 1

    @classmethod
    def ahead_at_click(cls, stream, rate):
        """By so many packets the receiver's count can be ahead of the
        sender's. Clear Stats takes these off the received ones only."""
        age = cls.sender_age(stream) + (
            cls.COPY if stream.get("rx_engine") == "dpdk" else 0)
        return int(rate * age + 1)

    @classmethod
    def sender_age(cls, stream):
        if stream.get("dpdk_enable"):
            return cls.WORKER
        return cls.BATCH if "seq_expected" in stream else cls.OLD_BATCH

    @classmethod
    def settle(cls, clicked, stream):
        """``clicked``: what the table takes off since Clear Stats. Packets that
        had not come at the click were lost, or they were on their way. The
        next ones that come tell which it was."""
        came, numbers = clicked.get("came"), cls.numbers(stream)
        if came is None or not numbers or numbers[0] - numbers[1] <= came:
            return
        sent, now = numbers
        lost = min(now, max(clicked["lost"], clicked["tx_count"] - came))
        missing = clicked["missing"]
        if missing is not None and now - missing < (sent - missing - came) / 2:
            lost = missing          # most of them came
        clicked.update(rx_count=clicked["tx_count"] - lost, lost=lost, on_way=0,
                       ahead=0, numbers=(came + lost, lost), came=None)

    @staticmethod
    def _exact(tx, lost):
        return lost * 100.0 / tx, True, (
            f"{lost:,} of {tx:,} packets were not received.")

    @staticmethod
    def _about(sent, missing, unsure):
        if missing > unsure:
            return min(100.0, missing * 100.0 / sent), True, (
                f"About {missing:,} of {sent:,} packets were not received.")
        most = min(sent, max(0, missing) + unsure)
        return most * 100.0 / sent, False, (
            f"At most {most:,} of {sent:,} packets are lost. It can be fewer or none: the\n"
            f"sender and the receiver count at different moments. The exact loss is\n"
            f"shown when the stream has ended.")

    @classmethod
    def _ended(cls, tx, lost, missing, ahead):
        if not ahead:           # it is known what was lost before Clear Stats
            return cls._exact(tx, min(tx, max(0, missing)))
        if lost <= ahead and missing > 0:
            return min(100.0, missing * 100.0 / tx), False, (
                f"{missing:,} packets were not received. They were lost "
                f"before or after Clear Stats.")
        return cls._exact(tx, max(0, min(lost, missing)) if lost > ahead else 0)

    def _running(self, tx, rx, missing, ahead, stream, numbers):
        rate = stream.get("tx_rate") or 0.0
        self.silent = False
        if rate <= 0:
            return self.value
        # A DPDK receiver is read when the client asks, its sender up to 2 s
        # before. The next count of the sender is late enough for "most".
        rx_is_newer = stream.get("rx_engine") == "dpdk"
        received = tx - missing
        looks = self.looks
        if looks and looks[-1]["tx"] == tx:     # the same count of the server
            same = looks.pop()
            if rx_is_newer:
                missing = max(missing, same["missing"])
        elif looks and looks[-1]["gap"] is None:
            looks[-1]["gap"] = tx - looks[-1]["received"]
        looks.append({"tx": tx, "rx": rx, "missing": missing, "rate": rate,
                      "received": received, "numbers": numbers,
                      "gap": None if rx_is_newer else missing})
        del looks[:-self.LOOKS]
        # One look can have a rate that is too low: the stream began in the
        # middle of the 2 s, or a worker said its count only once in them.
        self.rate = max(look["rate"] for look in looks)
        on_way = self.on_way(stream, self.rate)
        known = [look for look in looks if look["gap"] is not None]
        for look in known:
            look["most"] = max(
                0, look["gap"] + self.rate * self.sender_age(stream) + 1)
        if known:       # it was not lost when fewer are missing now
            self.sure = deque((lost for lost in self.sure
                               if lost <= known[-1]["most"]), self.sure.maxlen)
        if len(looks) > 1:
            self.sure.append(tx - rx - ahead - on_way)
        self.least = max([0, *self.sure])

        # Two counts of the server without a new packet. One is not enough:
        # at the start the receiver may only just begin.
        start = [{"tx": 0, "rx": 0, "numbers": None}] if len(looks) > 1 else []
        silent = max(tx - look["tx"] for look in start + looks
                     if look["rx"] == rx and look["numbers"] == numbers)
        self.silent = silent > self.rate * (3 if rx_is_newer else self.ON_WAY) + 1
        if self.silent:
            return 100.0, True, "Nothing is received now."
        if not known:
            return self.NOT_YET
        least = self.least / tx
        # The looks of before the loss would make "most" too small. That is
        # seen late with a DPDK receiver, so take only the last one.
        if least and rx_is_newer:
            known = known[-1:]
        share = min(1.0, min(look["most"] / look["tx"] for look in known))
        close = 0 < least and share <= 3 * least
        if close:               # it is between the two
            share = (least + max(least, share)) / 2

        # It may lose more now than before, as far as that is sure.
        sure, now = share, None
        for look in looks[:-1]:
            sent = tx - look["tx"]
            if (missing - on_way - look["most"]) / sent > sure:
                sure = (missing - on_way - look["most"]) / sent
                now = min(1.0, (missing - look["missing"]) / sent)
        if now is not None:
            return now * 100.0, True, (
                f"The loss of the last seconds. Since the start or Clear "
                f"Stats it is {share * 100.0:.2f}%.")
        packets = f"{round(share * tx):,} of {tx:,} packets"
        if close:
            return share * 100.0, True, f"About {packets} were not received."
        if len(looks) < self.LOOKS:
            return self.NOT_YET
        return share * 100.0, False, (
            f"At most {packets} are lost. It can be fewer{'' if least else ' or none'}:\n"
            f"what is sent and what is received is not counted at the same\n"
            f"moment. The exact loss is shown when the stream has ended.")


class ThroughputChart(QWidget):
    """Lightweight rolling-line chart for live throughput.

    No matplotlib / pyqtgraph dep — pure QPainter. Holds a rolling
    deque of (timestamp, dict) samples, draws one line per interface,
    auto-scales Y, slides a fixed-width time window.

    add_sample(iface_to_value, ts) is called from the existing polling
    tick; paintEvent renders.
    """

    # Window of time to show on the X axis (seconds).
    WINDOW_SEC = 60
    # Distinct line colors cycled through interfaces (in selection order).
    PALETTE = [
        QColor("#2563eb"),  # blue
        QColor("#16a34a"),  # green
        QColor("#dc2626"),  # red
        QColor("#d97706"),  # amber
        QColor("#7c3aed"),  # purple
        QColor("#0891b2"),  # cyan
    ]
    LEGEND_LINES = 5

    def __init__(self, parent=None):
        super().__init__(parent)
        # samples: deque of (timestamp_seconds, {iface_name: bps_value})
        self._samples = deque(maxlen=300)  # ~5 min at 1 Hz
        # Title + Y-axis unit derived from current series ("Gbps" / "Mbps" / "fps").
        self._title = "Aggregate TX Bit Rate (last 60s)"
        self.setMinimumHeight(180)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        # Fill background through stylesheet so it matches the surrounding tabs.
        self.setStyleSheet("background: #ffffff;")

    def add_sample(self, iface_to_bps, ts=None):
        """Add a sample point. iface_to_bps is {iface_name: bps_value}.
        Multiple interfaces can be tracked simultaneously.

        v0.5.415 (audit stats-DD3): use monotonic() instead of wall-
        clock time(). Pre-fix an NTP step-back of N seconds would
        stamp new samples in the past, leaving `now = _samples[-1][0]`
        pointing at the future timestamp — the sliding-window filter
        (`t_min = now - WINDOW_SEC`) then excluded the fresh samples
        or included stale ones, breaking the chart for
        WINDOW_SEC + jump seconds. Every other timestamped state in
        this file (pin dict, backoff, last-seen) already uses
        monotonic(); this was the one hold-out."""
        if ts is None:
            ts = _time.monotonic()
        self._samples.append((ts, dict(iface_to_bps or {})))
        self.update()  # schedule paint

    def clear_samples(self):
        self._samples.clear()
        self.update()

    def remove_iface_by_prefix(self, prefix):
        """Drop every iface whose name starts with `prefix` from every
        historical sample. Used when a TGen chassis is removed so its
        per-interface lines vanish from the chart immediately instead
        of taking up to WINDOW_SEC to slide out of the visible window.
        """
        if not prefix:
            return
        new_samples = deque(maxlen=self._samples.maxlen)
        for ts, vals in self._samples:
            if not isinstance(vals, dict):
                new_samples.append((ts, vals))
                continue
            filtered = {k: v for k, v in vals.items()
                        if not (isinstance(k, str) and k.startswith(prefix))}
            new_samples.append((ts, filtered))
        self._samples = new_samples
        self.update()

    def _samples_iface_history(self):
        """Set of iface names that have appeared in any visible sample.

        Used by the polling code to keep an iface charted (with value 0)
        even after it stops sending, until it slides out of the window —
        otherwise the line just disappears mid-chart, which looks like a
        bug rather than "traffic stopped."
        """
        if not self._samples:
            return set()
        now = self._samples[-1][0]
        t_min = now - self.WINDOW_SEC
        seen = set()
        for ts, vals in self._samples:
            if ts < t_min:
                continue
            seen.update(vals.keys())
        return seen

    @staticmethod
    def legend_names(ports):
        """{port: its name in the legend}. Two servers often have ports of the
        same name, so the server stands there as soon as there are several."""
        parts = {port: port.split(" - ", 1) if " - " in port else ["", port]
                 for port in ports}
        several = len({tg for tg, _name in parts.values()}) > 1
        return {port: port if several else name for port, (_tg, name) in parts.items()}

    @staticmethod
    def _format_bps(v):
        if v <= 0:
            return "0"
        if v >= 1e9:
            return f"{v / 1e9:.1f} Gbps"
        if v >= 1e6:
            return f"{v / 1e6:.1f} Mbps"
        if v >= 1e3:
            return f"{v / 1e3:.1f} Kbps"
        return f"{v:.0f} bps"

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        # Background already set via stylesheet but redraw for safety
        p.fillRect(0, 0, w, h, QColor("#ffffff"))

        # Layout
        margin_l, margin_r = 70, 16
        margin_t, margin_b = 36, 28
        plot_x0 = margin_l
        plot_y0 = margin_t
        plot_w = max(1, w - margin_l - margin_r)
        plot_h = max(1, h - margin_t - margin_b)

        # Title
        p.setPen(QColor("#1f2937"))
        title_font = QFont(self.font())
        title_font.setPointSize(11)
        title_font.setBold(True)
        p.setFont(title_font)
        p.drawText(6, 18, self._title)

        # No data yet
        if not self._samples:
            p.setPen(QColor("#9ca3af"))
            small = QFont(self.font()); small.setPointSize(10)
            p.setFont(small)
            p.drawText(plot_x0 + plot_w // 2 - 80, plot_y0 + plot_h // 2,
                       "Waiting for samples…")
            return

        # Determine time window
        now = self._samples[-1][0]
        t_min = now - self.WINDOW_SEC
        # Iface ordering = first-seen order across the visible window
        iface_order = []
        seen = set()
        for ts, vals in self._samples:
            if ts < t_min:
                continue
            for iface in vals:
                if iface not in seen:
                    seen.add(iface)
                    iface_order.append(iface)

        # Determine Y max across all visible series. We want the SUM
        # across ifaces (when stacked) but here each series is drawn
        # separately, so y_max is the max single-series value.
        y_max = 0.0
        for ts, vals in self._samples:
            if ts < t_min:
                continue
            for v in vals.values():
                if v > y_max:
                    y_max = v
        if y_max <= 0:
            y_max = 0.9e9       # nothing is sent: any scale with round numbers

        # Round y_max up to a chart-friendly top with ~5% headroom so
        # the line doesn't kiss the top edge.
        #
        # OLD bug: the loop was `while step * 8 < y_max: step *= 2`
        # but y_top was `step * 4`. For y_max = 400 Gbps, step = 50,
        # `step * 8 = 400 < 400` is false → loop exits → y_top = 200.
        # Result: the line shot off the top of a chart whose Y axis
        # claimed to top out at 200 Gbps.
        #
        # New: pick the smallest "nice" multiple of a power of 10 that
        # is >= y_max with headroom, from the set {1, 2, 2.5, 5, 10}.
        # All five divide cleanly into 5 intervals so tick labels
        # come out as round numbers (0/100/200/300/400/500 for a
        # 500 Gbps top, etc.).
        import math
        target = y_max * 1.05
        log = math.log10(max(target, 1.0))
        pow10 = 10 ** math.floor(log)
        y_top = 10 * pow10  # fallback / decade-overflow
        for m in (1.0, 2.0, 2.5, 5.0, 10.0):
            candidate = m * pow10
            if candidate >= target:
                y_top = candidate
                break

        # The numbers of the scale, and as much room as they need
        N_TICKS = 5
        label_font = QFont(self.font()); label_font.setPointSize(9)
        p.setFont(label_font)
        scale = [self._format_bps(y_top * i / N_TICKS) for i in range(N_TICKS + 1)]
        widths = [p.fontMetrics().horizontalAdvance(text) for text in scale]
        plot_x0 = max(widths) + 14
        plot_w = max(1, w - plot_x0 - margin_r)

        # Axes
        axis_pen = QPen(QColor("#cbd5e1"))
        axis_pen.setWidth(1)
        p.setPen(axis_pen)
        p.drawLine(plot_x0, plot_y0, plot_x0, plot_y0 + plot_h)  # Y axis
        p.drawLine(plot_x0, plot_y0 + plot_h,
                   plot_x0 + plot_w, plot_y0 + plot_h)  # X axis

        # Y-axis labels — 5 intervals (6 labels including 0). With the
        # {1, 2, 2.5, 5, 10} × 10^N y_top picker above this gives clean
        # tick values: top=100→step=20, top=200→step=40, top=250→step=50,
        # top=500→step=100, top=1000→step=200.
        p.setPen(QColor("#6b7280"))
        for i in range(N_TICKS + 1):
            y_px = plot_y0 + plot_h - int(plot_h * i / N_TICKS)
            p.drawText(plot_x0 - 8 - widths[i], y_px + 4, scale[i])
            # Faint grid line
            grid_pen = QPen(QColor("#f3f4f6"))
            grid_pen.setWidth(1)
            p.setPen(grid_pen)
            if i > 0:
                p.drawLine(plot_x0 + 1, y_px, plot_x0 + plot_w, y_px)
            p.setPen(QColor("#6b7280"))

        # X-axis labels (-60s, -45s, -30s, -15s, now)
        for i, off in enumerate((-60, -45, -30, -15, 0)):
            x_px = plot_x0 + int(plot_w * (i / 4))
            label = "now" if off == 0 else f"-{-off}s"
            p.drawText(x_px - 12, plot_y0 + plot_h + 18, label)

        # Plot series
        for idx, iface in enumerate(iface_order):
            color = self.PALETTE[idx % len(self.PALETTE)]
            line_pen = QPen(color)
            line_pen.setWidth(2)
            p.setPen(line_pen)
            points = []
            for ts, vals in self._samples:
                if ts < t_min:
                    continue
                v = vals.get(iface, 0.0)
                x = plot_x0 + int(plot_w * (ts - t_min) / self.WINDOW_SEC)
                y = plot_y0 + plot_h - int(plot_h * (v / y_top)) if y_top > 0 else plot_y0 + plot_h
                points.append(QPointF(x, y))
            if len(points) >= 2:
                for i in range(len(points) - 1):
                    p.drawLine(points[i], points[i + 1])

        # Legend (top-right)
        p.setFont(label_font)
        names = self.legend_names(iface_order)
        shown = [names[iface] for iface in iface_order[:self.LEGEND_LINES]]
        if len(iface_order) > self.LEGEND_LINES:
            shown.append(f"and {len(iface_order) - self.LEGEND_LINES} more")
        widest = max((p.fontMetrics().horizontalAdvance(name) for name in shown), default=0)
        legend_x = max(plot_x0 + 4, plot_x0 + plot_w - widest - 26)
        legend_y = plot_y0 + 4
        for idx, name in enumerate(shown):
            if idx < self.LEGEND_LINES:
                p.setPen(QPen(self.PALETTE[idx % len(self.PALETTE)], 3))
                p.drawLine(legend_x, legend_y + 6, legend_x + 14, legend_y + 6)
            p.setPen(QColor("#1f2937"))
            p.drawText(legend_x + 18, legend_y + 10, name)
            legend_y += 16

        p.end()


def has_timestamps(stream):
    """Whether the packets of a stream carry the time at which they were sent.
    Only the DPDK sender puts it in."""
    return bool((stream.get("enable_timestamps") or stream.get("latency_enabled"))
                and stream.get("dpdk_enable")
                and stream.get("runtime_engine") not in ("scapy", "rdma"))


def why_no_latency(stream):
    """Why the latency of a stream that DPDK sends can't be measured, or None"""
    if stream.get("rx_engine") == "dpdk":
        return ("The DPDK receiver takes the packets, and it does not measure latency.\n"
                "Choose Scapy as the receiver of this stream to see it.")
    if elsewhere(stream.get("rx_interface")):
        return ("The packets arrive on another server. Its clock can't be compared, so the\n"
                "latency is known only for a stream that one server sends and receives.")
    return None


def port_that_measures(stream):
    """The port at which the packets of a stream come in"""
    port = stream.get("rx_interface") or stream.get("interface") or ""
    return port.split("Port:")[-1].strip()


def latency_ports(streams):
    """{stream ID: the UDP port that its packets go to}, for the server, which
    finds the timestamps by it. DPDK sends to its own when the stream says 0."""
    ports = {}
    for stream in (one for group in streams.values() for one in group):
        udp = (stream.get("protocol_data") or {}).get("udp") or {}
        l4 = stream.get("L4") or (stream.get("protocol_selection") or {}).get("L4")
        try:
            port = int(udp.get("udp_destination_port") or 0) if l4 == "UDP" else 0
        except (TypeError, ValueError):
            port = 0
        ports[stream.get("stream_id")] = port if 0 < port < 65536 else (
            udp_ports.RDMA if l4 in ("RoCEv2", "UEC") else udp_ports.DESTINATION)
    return ports


class StatisticsFetchWorker(QThread):
    """Background worker for fetching statistics to prevent UI blocking."""

    # Each poll has a worker of its own, these are for all of them.
    _measured = set()       # {(server, port)} whose latency was asked for
    _latencies = {}         # {(server, stream ID): the last answer}
    
    # Signals
    interfaces_fetched = pyqtSignal(dict, dict)  # (server, interfaces_data)
    stream_stats_fetched = pyqtSignal(dict, list)  # (server, stream_stats)
    fetch_error = pyqtSignal(dict, str)  # (server, error_message)
    finished = pyqtSignal()  # Signal when all fetches complete
    
    def __init__(self, servers, fetch_type="both", connection_manager=None, parent=None,
                 udp_ports=None):
        super().__init__(parent)
        self.udp_ports = udp_ports or {}    # from latency_ports()
        self.servers = servers  # List of server dicts
        self.fetch_type = fetch_type  # "interfaces", "streams", or "both"
        self.connection_manager = connection_manager
        self._should_stop = False
    
    def stop(self):
        """Request the worker to stop gracefully."""
        self._should_stop = True
    
    def _ask(self, url, timeout):
        """One more try after a second: a server that is busy for a moment is
        not offline. The retries of the shared connection take up to 23 s,
        and all that time a dead server was shown as online."""
        ask = self.connection_manager.quick_get if self.connection_manager else requests.get
        for last in (False, True):
            try:
                answer = ask(url, timeout=timeout)
                if last or self._should_stop or answer.status_code < 500:
                    return answer
            except requests.RequestException:
                if last or self._should_stop:
                    raise
            _time.sleep(1)

    def run(self):
        """Fetch statistics from all servers in background thread."""
        for server in self.servers:
            if self._should_stop:
                break
            
            if not server.get("online", True):
                continue
            
            server_address = server.get("address")
            
            # Fetch interfaces if needed.
            # Timeouts bumped from 2s/1s to 4s/3s — at 1s the polling timer was
            # racing the server while it was busy writing stream stats DB entries
            # (~1000 pps active streams), causing constant
            # "Read timed out" retry warnings even on a healthy server.
            if self.fetch_type in ("interfaces", "both"):
                try:
                    response = self._ask(f"{server_address}/api/interfaces", timeout=4)
                    if response.status_code == 200:
                        interfaces = response.json()
                        self.interfaces_fetched.emit(server, {"interfaces": interfaces, "status_code": 200})
                    else:
                        self.fetch_error.emit(server, f"HTTP {response.status_code}")
                except Exception as e:
                    self.fetch_error.emit(server, str(e))
                    continue    # it is away, and the next server waits

            # Fetch stream stats if needed
            if self.fetch_type in ("streams", "both"):
                asked_at = _time.monotonic()
                try:
                    response = self._ask(f"{server_address}/api/streams/stats", timeout=3)

                    if response.status_code == 200:
                        stream_stats = response.json().get("active_streams", [])
                        # Annotate each stream with latency stats from the
                        # server's sampler of its iface and UDP port. We do
                        # one fetch per iface and port in the response (cached
                        # locally for this tick) so a 16-stream / 1-iface test
                        # with one port only makes a single extra HTTP call.
                        # The endpoint is idempotent — it lazily starts the
                        # sampler on first call, then returns cached rolling
                        # stats. It reads every packet, which costs a Scapy
                        # stream on the server most of its rate, so only while
                        # there is something to measure.
                        latency_by_iface = {}

                        def sampler_of(s):
                            sid = s.get("stream_id") or s.get("id")
                            return port_that_measures(s), self.udp_ports.get(sid, udp_ports.DESTINATION)

                        wanted = dict.fromkeys(
                            sampler_of(s) for s in stream_stats
                            if port_that_measures(s) and has_timestamps(s)
                            and not why_no_latency(s)
                            and str(s.get("status")).lower() == "running"
                        )
                        self._stop_measuring(server_address, {iface for iface, _ in wanted})
                        def ask(one):
                            if self._should_stop:
                                return
                            iface, udp_port = one
                            self._measured.add((server_address, iface))
                            try:
                                url = (f"{server_address}/api/latency/stats"
                                       f"?iface={iface}&udp_port={udp_port}")
                                if self.connection_manager:
                                    lat_resp = self.connection_manager.get(url, timeout=2)
                                else:
                                    lat_resp = requests.get(url, timeout=2)
                                answer = lat_resp.json()
                                if lat_resp.status_code == 200:
                                    latency_by_iface[one] = answer
                                elif answer.get("error"):
                                    latency_by_iface[one] = {"why_not": answer["error"]}
                            except Exception:
                                # Sampler unavailable / endpoint missing on
                                # an older server — leave the cell as "—"
                                # rather than failing the whole stats poll.
                                pass

                        if wanted:      # each UDP port is a request of its own
                            with ThreadPoolExecutor(min(8, len(wanted))) as several:
                                list(several.map(ask, wanted))
                        for s in stream_stats:
                            s["_asked_at"] = asked_at
                            if not has_timestamps(s):
                                continue
                            sid = s.get("stream_id") or s.get("id") or ""
                            if str(s.get("status")).lower() != "running":
                                # It has ended and keeps its last value.
                                s["_latency"] = self._latencies.get((server_address, sid))
                                continue
                            if sampler_of(s) in latency_by_iface:
                                iface_blob = latency_by_iface[sampler_of(s)]
                                # v0.3.5: prefer the per-stream
                                # snapshot when the server returns
                                # one for this stream's ID. Pre-
                                # v0.3.5 the server only returned an
                                # iface-aggregate latency dict — two
                                # streams on the same iface got the
                                # SAME mixed-samples blob. Falls
                                # back to the aggregate when:
                                #   * server is older (no `streams`
                                #     field in response)
                                #   * no signature seen for this sid
                                #     yet (flow_tracking=off or
                                #     warmup window)
                                streams_map = (
                                    iface_blob.get("streams") or {}
                                ) if isinstance(iface_blob, dict) else {}
                                per_stream = (streams_map.get(sid)
                                              if sid else None)
                                if per_stream:
                                    s["_latency"] = per_stream
                                else:
                                    s["_latency"] = iface_blob
                                self._latencies[server_address, sid] = s["_latency"]
                        self.stream_stats_fetched.emit(server, stream_stats)
                    else:
                        self.fetch_error.emit(server, f"HTTP {response.status_code}")
                except Exception as e:
                    self.fetch_error.emit(server, str(e))
        
        self.finished.emit()

    def _stop_measuring(self, server_address, needed):
        """End what this client began on the ports of a server where no stream
        with timestamps runs any more. It does not end by itself."""
        for one in [one for one in list(self._measured)     # other polls change it
                    if one[0] == server_address and one[1] not in needed]:
            self._measured.discard(one)
            try:
                requests.post(f"{server_address}/api/latency/stop",
                              json={"iface": one[1]}, timeout=2)
            except Exception as why:
                logger.debug(f"[LATENCY] {one[1]} on {server_address} is still measured: {why}")


class TrafficGenClientStatisticsSection():
    SLOW_AFTER_S = 8        # so long below its rate, then a stream is marked

    # v0.5.405 (audit stats-W1 + W2): shared helper for client-side
    # stop paths. Every code path that stops a stream (stop_stream,
    # stop_all_streams, _stop_stream_by_id — all in stream_logic.py)
    # calls _pin_client_stop(sid) so update_per_stream_statistics
    # and _refresh_stream_status_in_place force red for a 15 s
    # grace window regardless of what the server's stats say. This
    # is what stops the "clicked Stop, row stays green" symptom
    # the user reported after v0.5.404.
    def _pin_client_stop(self, stream_id):
        """Mark `stream_id` as client-stopped now. For the next
        ~15 s, all status paints will force red regardless of
        server-side stats — protects against server race windows
        (final in-flight batch, tracker drop, DB write lag) from
        flipping the row back to green."""
        if not stream_id:
            logger.debug(
                "[STATE-PIN] pin refused — stream_id is falsy"
            )
            return
        import time as _time_mod
        _pinned = getattr(self, "_client_stopped_streams", None)
        if _pinned is None:
            _pinned = {}
            self._client_stopped_streams = _pinned
        _pinned[stream_id] = _time_mod.monotonic()
        # v0.5.409 (audit stream-diag): every pin change logged
        # so [STATE-PIN] traces the client-stop dict lifecycle.
        try:
            import traceback as _tb_pin
            _caller = ""
            _stack = _tb_pin.extract_stack(limit=3)
            if len(_stack) >= 2:
                _frame = _stack[-2]
                _caller = f"{_frame.name}@{_frame.lineno}"
        except Exception:
            _caller = "?"
        logger.debug(
            f"[STATE-PIN] SET sid={stream_id} caller={_caller} "
            f"pin_dict_size={len(_pinned)}"
        )

    def _clear_client_stop(self, stream_id):
        """v0.5.405 (audit stats-W3): drop the client-stop pin for
        `stream_id`. Called from start paths so a restarted stream
        can immediately paint green again without waiting for the
        grace window to expire."""
        if not stream_id:
            return
        _pinned = getattr(self, "_client_stopped_streams", None)
        if _pinned is None:
            return
        _had = stream_id in _pinned
        _pinned.pop(stream_id, None)
        # v0.5.409 (audit stream-diag): only log real removals so
        # spurious clears (start-path called with no prior pin)
        # don't drown the log.
        if _had:
            try:
                import traceback as _tb_clr
                _caller = ""
                _stack = _tb_clr.extract_stack(limit=3)
                if len(_stack) >= 2:
                    _frame = _stack[-2]
                    _caller = f"{_frame.name}@{_frame.lineno}"
            except Exception:
                _caller = "?"
            logger.debug(
                f"[STATE-PIN] CLEAR sid={stream_id} caller={_caller} "
                f"pin_dict_size={len(_pinned)}"
            )

    def setup_traffic_statistics_section(self):
        self.statistics_group = QGroupBox("Traffic Statistics")
        # Pull the QGroupBox's internal padding right in. Default Qt
        # leaves ~16px on each side which is the "gray gap" the user
        # sees around the Clear Stats button — even with a tight
        # button_layout, the parent group still pads its contents.
        # Trim to almost-flush so all spare height inside the dock
        # goes to the tables, not to chrome.
        self.statistics_group.setStyleSheet(
            "QGroupBox { margin: 0; padding: 0 4px 2px 4px; border: none; }"
        )
        layout = QVBoxLayout()
        layout.setContentsMargins(2, 2, 2, 2)
        layout.setSpacing(2)

        # Affordance hint — tells the user they can detach the stats
        # dock into a floating window (a QDockWidget feature that's
        # technically discoverable via drag-the-titlebar or the
        # float-button in the title chrome, but most users don't
        # find it without a nudge). Subtle styling so it doesn't
        # compete with the actual data tables for attention.
        self.stats_dock_hint = QLabel(
            "💡  Double-click the title bar (or drag it) to pop the "
            "Traffic Statistics out into a separate window."
        )
        self.stats_dock_hint.setStyleSheet(
            "QLabel {"
            "  color: #6b7280;"
            "  font-size: 11px;"
            "  font-style: italic;"
            "  padding: 4px 10px;"
            "  background-color: #f9fafb;"
            "  border-left: 3px solid #93c5fd;"
            "  border-radius: 2px;"
            "}"
        )
        self.stats_dock_hint.setToolTip(
            "Click the 'X' icon in the title bar to close the pane.\n"
            "Bring it back any time via View → Traffic Statistics Pane,\n"
            "or use 'Re-dock Traffic Statistics' if it gets stranded."
        )
        layout.addWidget(self.stats_dock_hint)

        # Create tab widget for statistics
        self.statistics_tab_widget = QTabWidget()
        
        # Tab 1: Interface Statistics
        interface_stats_tab = QWidget()
        interface_stats_layout = QVBoxLayout(interface_stats_tab)
        
        # Interface Statistics Table
        self.statistics_table = QTableWidget()
        EmptyStateOverlay(
            self.statistics_table,
            "Click a server on the left to see its ports here. "
            "Tick Select to see several servers together.")
        self.statistics_table.setWordWrap(False)  # else cut at a hyphen or a colon
        self.statistics_table.setRowCount(12)
        self.statistics_table.setColumnCount(0)
        self.statistics_table.setVerticalHeaderLabels([
            "Status", "Sent Frames", "Received Frames", "Sent Bytes", "Received Bytes",
            "Send Frame Rate (fps)", "Receive Frame Rate (fps)", "Send Bit Rate (bps)",
            "Receive Bit Rate (bps)", "Errors", "Packets Lost", "Loss %"
        ])
        
        # Apply professional styling — bumped for readability:
        # body 11px → 13px, header 11px → 12px, header bg/contrast strengthened
        # so column titles stand out from cells. Cell padding 4/8 → 6/10 gives
        # rows more breathing room on a 1080p screen.
        table_style = """
            QTableWidget {
                background-color: #ffffff;
                alternate-background-color: #f5f7fa;
                border: 1px solid #cbd5e1;
                border-radius: 4px;
                font-size: 13px;
                outline: none;
                color: #111827;
                gridline-color: #e5e7eb;
                selection-background-color: #dbeafe;
                selection-color: #1e40af;
            }
            QTableWidget::item {
                padding: 6px 10px;
                border: none;
            }
            QTableWidget::item:selected {
                background-color: #dbeafe;
                color: #1e40af;
            }
            QTableWidget::item:hover:!selected {
                background-color: #eef2f7;
            }
            QHeaderView::section {
                background-color: #e5e7eb;
                padding: 3px 8px;
                border: 1px solid #cbd5e1;
                border-left: none;
                border-top: none;
                font-weight: 700;
                font-size: 11px;
                color: #1f2937;
                letter-spacing: 0.3px;
            }
            QHeaderView::section:first {
                border-left: 1px solid #cbd5e1;
            }
            QTableCornerButton::section {
                background-color: #e5e7eb;
                border: 1px solid #cbd5e1;
            }
        """
        self.statistics_table.setStyleSheet(table_style)
        self.statistics_table.setAlternatingRowColors(True)

        # Set font — bumped 10pt → 12pt for live throughput readouts.
        # The stats dock is where you check whether traffic is hitting
        # line rate; cell text needs to be readable across the room.
        font = QFont()
        font.setFamily("Monaco, Consolas, 'Courier New', monospace")
        font.setPointSize(12)
        self.statistics_table.setFont(font)
        # Taller rows so 12pt monospace doesn't clip and rows are easier
        # to track row-by-row when scanning multiple interfaces.
        self.statistics_table.verticalHeader().setDefaultSectionSize(32)
        self.statistics_table.verticalHeader().setMinimumSectionSize(28)
        # Cap horizontal-header height so font-metric quirks can't push
        # it taller than the styled padding implies.
        self.statistics_table.horizontalHeader().setFixedHeight(22)
        
        port_filter_line, self.port_filter_edit = self._filter_line(
            "Server / port …",
            "Show only the ports whose name has this text, for example those "
            "of a test next to each other.", self._show_the_ports_wanted)
        interface_stats_layout.addLayout(port_filter_line)
        interface_stats_layout.addWidget(self.statistics_table)
        interface_stats_layout.setContentsMargins(0, 0, 0, 0)
        
        # Tab 2: Stream Statistics
        stream_stats_tab = QWidget()
        stream_stats_layout = QVBoxLayout(stream_stats_tab)
        
        # Stream Statistics Table
        self.stream_statistics_table = QTableWidget()
        EmptyStateOverlay(
            self.stream_statistics_table,
            "No stream is running. Start one in the Streams tab.")
        self.stream_statistics_table.setWordWrap(False)  # else cut at a hyphen or a colon
        self.stream_statistics_table.setColumnCount(13)
        self.stream_statistics_table.setHorizontalHeaderLabels([
            "Stream Name", "Interface", "Engine", "TX Count", "RX Count",
            "TX Rate", "RX Rate", "TX Bit Rate", "RX Bit Rate",
            "Latency (μs)", "Loss %", "Status", "Flow Tracking",
        ])
        self.stream_statistics_table.setStyleSheet(table_style)
        self.stream_statistics_table.setAlternatingRowColors(True)
        self.stream_statistics_table.setFont(font)
        self.stream_statistics_table.setSortingEnabled(True)
        self.stream_statistics_table.verticalHeader().setDefaultSectionSize(32)
        self.stream_statistics_table.verticalHeader().setMinimumSectionSize(28)
        self.stream_statistics_table.horizontalHeader().setFixedHeight(22)
        self._stream_stats_by_hand, self._stream_stats_sizing = set(), False
        self.stream_statistics_table.horizontalHeader().sectionResized.connect(
            self._stream_stats_column_resized)

        # v0.3.11: filter input ABOVE the Stream Statistics table
        # (matches the Devices / L2 Emulation / Stateful TCP / Streams
        # configuration-tab convention). Previously this widget sat in
        # the dock's bottom action bar next to Export CSV, which the
        # user flagged as inconsistent — and which placed a "filter"
        # control nowhere near the table it actually filtered. State
        # lives on `self._stream_filter_needle` (lazy-init below) so
        # the widget can be torn down + rebuilt without losing the
        # current filter value across construction orders.
        if not hasattr(self, "_stream_filter_needle"):
            self._stream_filter_needle = ""
        _stream_filter_row, self.stream_filter_edit = self._filter_line(
            "Stream Name / Interface / Engine …",
            "Hide rows in the Stream Statistics table whose name / "
            "interface / engine don't match. Case-insensitive substring.",
            self._on_stream_filter_changed)
        stream_stats_layout.addLayout(_stream_filter_row)

        stream_stats_layout.addWidget(self.stream_statistics_table)
        stream_stats_layout.setContentsMargins(0, 0, 0, 0)
        
        # Tab 3: Live throughput chart — rolling 60s line chart of per-iface
        # TX bit-rate. Lightweight pure-QPainter implementation; no extra deps.
        live_chart_tab = QWidget()
        live_chart_layout = QVBoxLayout(live_chart_tab)
        live_chart_layout.setContentsMargins(4, 4, 4, 4)
        self.live_throughput_chart = ThroughputChart(live_chart_tab)
        live_chart_layout.addWidget(self.live_throughput_chart)

        # Add tabs to tab widget
        self.statistics_tab_widget.addTab(interface_stats_tab, "Interface Statistics")
        self.statistics_tab_widget.addTab(stream_stats_tab, "Stream Statistics")
        self.statistics_tab_widget.addTab(live_chart_tab, "Live Chart")
        # Don't auto-expand tabs to fill the bar — Qt's expand mode shrinks
        # text when the bar is narrow, which clipped "Interface Statistics"
        # to "nterface Statisti..." after the 13px font bump. Let each tab
        # size to its label + the min-width set in CSS instead.
        self.statistics_tab_widget.tabBar().setExpanding(False)
        self.statistics_tab_widget.tabBar().setUsesScrollButtons(True)
        self.statistics_tab_widget.tabBar().setElideMode(Qt.ElideNone)
        
        # Tab styling — compact:
        # - padding tightened 8/20 → 4/12 so tabs aren't oversized chips
        # - min-width dropped 170 → 0 (let labels size to content)
        # - font 13 → 12 (still legible but takes less vertical room)
        # Active tab keeps its 3px bottom-border + brighter blue so the
        # selected tab is still unmistakable.
        self.statistics_tab_widget.setStyleSheet("""
            QTabWidget::pane {
                border: 1px solid #cbd5e1;
                border-radius: 4px;
                background-color: #ffffff;
                top: -1px;
            }
            QTabBar::tab {
                background-color: #eef2f7;
                color: #374151;
                border: 1px solid #cbd5e1;
                border-bottom: none;
                border-top-left-radius: 4px;
                border-top-right-radius: 4px;
                padding: 4px 12px;
                margin-right: 2px;
                font-weight: 600;
                font-size: 12px;
            }
            QTabBar::tab:selected {
                background-color: #ffffff;
                color: #1d4ed8;
                border-bottom: 3px solid #2563eb;
                font-weight: 700;
            }
            QTabBar::tab:hover:!selected {
                background-color: #dbeafe;
                color: #1e40af;
            }
        """)
        
        layout.addWidget(self.statistics_tab_widget, 1)  # stretch=1: tabs take all spare vertical room

        # Clear Stats button row — kept compact so it doesn't eat
        # vertical space inside the dock. Tight contentsMargins, a
        # fixed-height button, and zero spacing keep this row at
        # ~26px tall instead of the ~50px default Qt would give a
        # QHBoxLayout with a button.
        button_layout = QHBoxLayout()
        button_layout.setContentsMargins(0, 2, 0, 2)
        button_layout.setSpacing(0)
        button_layout.addStretch(1)

        self.clear_stats_button_traffic = QPushButton("Clear Stats")
        self.clear_stats_button_traffic.setFixedSize(110, 24)
        self.clear_stats_button_traffic.setCursor(Qt.PointingHandCursor)
        self.clear_stats_button_traffic.setToolTip(
            "Tare counters/byte totals to zero (baseline subtract). "
            "Per-second rates are instantaneous — no baseline needed."
        )
        # Match the action-bar's neutral-white + thin-gray-border style
        # (BTN_BASE in stream_control.py) so the Clear Stats button reads
        # as the same family of control. Slightly tinted hover to give a
        # subtle "destructive" cue without shouting — clearing is
        # unrecoverable, but it's only a visual reset (the underlying
        # cumulative counters survive).
        self.clear_stats_button_traffic.setStyleSheet(
            "QPushButton {"
            "  border: 1px solid #cbd5e1;"
            "  border-radius: 5px;"
            "  background-color: #ffffff;"
            "  color: #374151;"
            "  font-size: 11px;"
            "  font-weight: 500;"
            "  padding: 0 8px;"
            "}"
            "QPushButton:hover {"
            "  background-color: #fef2f2;"   # subtle red tint
            "  border-color: #f87171;"
            "  color: #b91c1c;"
            "}"
            "QPushButton:pressed {"
            "  background-color: #fee2e2;"
            "  border-color: #ef4444;"
            "}"
            "QPushButton:disabled {"
            "  background-color: #f9fafb;"
            "  border-color: #e5e7eb;"
            "  color: #9ca3af;"
            "}"
        )
        self.clear_stats_button_traffic.clicked.connect(self.clear_cached_statistics)
        button_layout.addWidget(self.clear_stats_button_traffic)

        # Export CSV — dumps the currently visible stats tables to a
        # single CSV with one section per table (Interface Statistics,
        # then Stream Statistics). Useful for attaching a snapshot to a
        # test report without screenshotting. Sits flush against the
        # Clear Stats button so the row stays compact.
        self.export_stats_button = QPushButton("Export CSV")
        self.export_stats_button.setFixedSize(110, 24)
        self.export_stats_button.setCursor(Qt.PointingHandCursor)
        self.export_stats_button.setToolTip(
            "Save the current Interface + Stream statistics tables to a "
            "CSV file. Captures whatever is on screen right now — clear "
            "first if you want a fresh baseline."
        )
        # Neutral style — non-destructive. Blue-tinted hover to read as
        # primary-ish without competing with Apply elsewhere.
        self.export_stats_button.setStyleSheet(
            "QPushButton {"
            "  border: 1px solid #cbd5e1;"
            "  border-radius: 5px;"
            "  background-color: #ffffff;"
            "  color: #374151;"
            "  font-size: 11px;"
            "  font-weight: 500;"
            "  padding: 0 8px;"
            "}"
            "QPushButton:hover {"
            "  background-color: #eff6ff;"
            "  border-color: #60a5fa;"
            "  color: #1d4ed8;"
            "}"
            "QPushButton:pressed {"
            "  background-color: #dbeafe;"
            "  border-color: #2563eb;"
            "}"
        )
        self.export_stats_button.clicked.connect(self.export_statistics_csv)
        button_layout.addWidget(self.export_stats_button)

        # ── v0.2.99: pause / last-refresh pair ─────────────────────────
        # Pause toggle + last-refresh chip stay in this bottom action
        # bar (next to Clear Stats / Export CSV) — they're dock-scoped,
        # not table-scoped. The v0.2.99 "filter / pause / last-refresh
        # trio" was split in v0.3.11: the substring filter moved to
        # sit ABOVE the Stream Statistics table (its real target) so
        # the dock matches the same "filter above table" convention as
        # the Devices / L2 / Stateful TCP / Streams configuration tabs.
        # State init — lazy, since this class is used as a mixin and
        # has no __init__ of its own.
        if not hasattr(self, "_refresh_paused"):
            self._refresh_paused = False

        # Pause-refresh toggle — flips `self._refresh_paused`. The two
        # update_* paths check the flag at entry and bail early if
        # paused. The polling timers in main.py keep firing (cheap)
        # but the GUI stops updating, which is what the operator
        # actually wants when grabbing a screenshot.
        self.pause_refresh_button = QPushButton("Pause")
        self.pause_refresh_button.setCheckable(True)
        self.pause_refresh_button.setFixedSize(72, 24)
        self.pause_refresh_button.setCursor(Qt.PointingHandCursor)
        self.pause_refresh_button.setToolTip(
            "Pause / resume the 2-second statistics refresh.\n"
            "Polling continues server-side; only the GUI freezes.\n"
            "Useful for screenshotting a stable snapshot."
        )
        self.pause_refresh_button.setStyleSheet(
            "QPushButton { border: 1px solid #cbd5e1; border-radius: 5px; "
            "background-color: #ffffff; color: #374151; font-size: 11px; "
            "font-weight: 500; padding: 0 8px; }"
            "QPushButton:hover { background-color: #f1f5f9; }"
            "QPushButton:checked { background-color: #fef3c7; "
            "border-color: #f59e0b; color: #92400e; font-weight: 600; }"
        )
        self.pause_refresh_button.toggled.connect(
            self._on_refresh_pause_toggled
        )
        button_layout.addWidget(self.pause_refresh_button)

        # Last-refresh time chip — updated whenever
        # update_stream_statistics_table finishes a non-paused rebuild.
        # Format: "Updated HH:MM:SS". Empty until the first refresh.
        self.last_refresh_label = QLabel("")
        self.last_refresh_label.setStyleSheet(
            "QLabel { color: #6b7280; font-size: 10px; padding: 0 6px; }"
        )
        self.last_refresh_label.setToolTip(
            "Time of the most recent successful statistics fetch.\n"
            "Stale (>5 s) text turns amber to flag a poll wedge."
        )
        button_layout.addWidget(self.last_refresh_label)

        layout.addLayout(button_layout, 0)  # stretch=0: never grows

        self.statistics_group.setLayout(layout)
        # NOTE: parent layout placement happens in main.py (currently a QDockWidget;
        # historically was self.splitter.addWidget). Don't attach here — main owns
        # the layout decision so we can switch container types without touching
        # this file again.

        # Initialize worker for background statistics fetching
        self._stats_worker = None
        self._poll_worker = None
        self._pending_stats_data = {}  # Store data from worker before processing
        self._pending_stream_stats = []  # Store stream stats from worker
        self._pending_poll_stream_stats = []  # Store poll stream stats from worker
    
    def fetch_and_update_statistics(self):
        """Fetch traffic statistics from all servers and display for selected ones."""
        if not self.server_interfaces:
            logger.info("No servers available. Wiping traffic statistics.")
            # Hard-reset, not soft clear — there are no servers, so the
            # column structure ("TG 0 - eth0", ...) should go too.
            # clear_statistics_table only zeros the cells; it deliberately
            # preserves columns for the 'Clear Stats' button flow.
            if hasattr(self, "reset_statistics_table_structure"):
                self.reset_statistics_table_structure()
            else:
                self.clear_statistics_table()
            # Also drop the persistent fallback cache so a subsequent
            # add-server doesn't re-display the old columns from
            # _last_statistics on first paint.
            self._last_statistics = {}
            return
        
        # If worker is already running, skip this call to prevent overlapping
        if self._stats_worker and self._stats_worker.isRunning():
            return
        
        # Start background worker to fetch data
        online_servers = [s for s in self.server_interfaces if s.get("online", True)]
        # v0.5.382 (W4): skip servers currently in backoff. Without
        # this, a partitioned server drags every 2s cycle into a
        # ≥3-second stall (per-request timeouts add up), silently
        # dropping subsequent ticks via the isRunning guard above.
        online_servers = [s for s in online_servers
                          if self._should_poll_server(s)]
        if not online_servers:
            if not any(s.get("online", True) for s in self.server_interfaces):
                self._refresh_stream_status_in_place()  # nobody is left to say "running"
            return

        # v0.5.400 (audit stats-Q4): disconnect the previous
        # worker's slots BEFORE rebinding self._stats_worker.
        # Pre-fix, the old worker's `finished` signal could still
        # be queued in the event loop when the next tick started.
        # When it fired, it invoked _on_stats_fetch_finished AFTER
        # the new cycle had already reset _pending_stats_data={}
        # at :954 → empty merged dict → reset_statistics_table_structure
        # → visible table clear/flicker before the new data lands.
        # The keepalive kept the OLD worker alive for ≥30 s so this
        # was a real race. Disconnecting drops the queued signal
        # deliveries pointed at this instance's slot bindings.
        _prev_worker = getattr(self, "_stats_worker", None)
        if _prev_worker is not None:
            for _sig_name in (
                "interfaces_fetched",
                "stream_stats_fetched",
                "fetch_error",
                "finished",
            ):
                try:
                    getattr(_prev_worker, _sig_name).disconnect()
                except (TypeError, RuntimeError):
                    # Already disconnected or C++ object gone.
                    pass
        self._stats_worker = StatisticsFetchWorker(
            online_servers,
            fetch_type="both",
            connection_manager=getattr(self, 'connection_manager', None),
            udp_ports=latency_ports(getattr(self, "streams", None) or {})
        )
        # CRITICAL: Qt-parent ownership. Without this, the next polling
        # cycle's `self._stats_worker = StatisticsFetchWorker(...)` drops
        # the only Python ref to the PREVIOUS worker. If that previous
        # worker's run() just returned but Qt's internal post-run cleanup
        # is still in flight, Python's GC destroys the C++ QThread and
        # the destructor sees isRunning() still true → "QThread:
        # Destroyed while thread is still running" → SIGABRT. The
        # isRunning() check above guards the common case but races on
        # the run-just-returned window. setParent moves ownership to Qt
        # entirely; Python GC of the wrapper is a no-op and Qt's
        # deleteLater (via finished→_on_stats_fetch_finished) handles
        # destruction cleanly on the event loop.
        # Permanent keepalive — see _keepalive_worker in menu_actions.py.
        # setParent + deleteLater proved unreliable on PyQt5 5.15.11 +
        # Python 3.14; a permanent ref (trimmed >30s after finish) is the
        # only thing that reliably dodges the destructor race.
        if hasattr(self, "_keepalive_worker"):
            self._keepalive_worker(self._stats_worker)
        self._stats_worker.interfaces_fetched.connect(self._on_interfaces_fetched)
        self._stats_worker.stream_stats_fetched.connect(self._on_stream_stats_fetched)
        self._stats_worker.fetch_error.connect(self._on_fetch_error)
        self._stats_worker.finished.connect(self._on_stats_fetch_finished)

        # Reset pending data
        self._pending_stats_data = {}
        self._pending_stream_stats = []

        self._stats_worker.start()
    
    def reset_statistics_table_structure(self):
        """Hard-reset: wipe columns + headers from both stats tables.

        Distinct from clear_statistics_table (soft-clear used by the
        'Clear Stats' button), which deliberately preserves the
        per-interface column structure so the user doesn't see the
        table briefly empty between Clear Stats and the next poll.

        Use this when the columns *should* go away — TGen removed,
        all servers offline, fresh session start. Without this, the
        column headers ("TG 0 - ens5np0", ...) keep showing labels
        for chassis that no longer exist.
        """
        try:
            if hasattr(self, "statistics_table") and self.statistics_table is not None:
                self.statistics_table.setColumnCount(0)
                self.statistics_table.setHorizontalHeaderLabels([])
        except Exception as e:
            logger.debug(f"[RESET STATS] interface table reset failed: {e}")
        try:
            if hasattr(self, "stream_statistics_table") and self.stream_statistics_table is not None:
                self.stream_statistics_table.setRowCount(0)
        except Exception as e:
            logger.debug(f"[RESET STATS] stream table reset failed: {e}")
        try:
            chart = getattr(self, "live_throughput_chart", None)
            if chart is not None and hasattr(chart, "clear_samples"):
                chart.clear_samples()
        except Exception as e:
            logger.debug(f"[RESET STATS] chart clear failed: {e}")

    def _forget_counts(self, tg_id):
        """Drop what was counted on the server that had this TG number."""
        self.__dict__.get("_counted_servers", {}).pop(tg_id, None)
        for name in ("_last_statistics", "_all_statistics", "_iface_baselines",
                     "_idle_counts", "_busy_ports", "_stream_pairs",
                     "_port_counts", "_stream_runs", "_first_answers"):
            cache = self.__dict__.get(name) or {}
            for key in [k for k in cache if k.startswith(f"TG {tg_id} - ")]:
                cache.pop(key)
        last = self.__dict__.get("_last_stream_stats") or {}
        for sid in [sid for sid, stream in last.items()
                    if str(stream.get("_tg_id")) == str(tg_id)]:
            for name in ("_last_stream_stats", "_stream_counter_history",
                         "_stopped_confirm_count", "_client_stopped_streams",
                         "_stream_baselines", "_latched_loss_pct"):
                (self.__dict__.get(name) or {}).pop(sid, None)

    def _open_servers(self):
        """An answer can be of a server that is not in this session."""
        return [(s.get("tg_id"), s.get("address"))
                for s in getattr(self, "server_interfaces", None) or []]

    def forget_former_servers(self):
        """Another session can have another server with the same TG number, or
        none. Its ports have the same names, but nothing in common."""
        counted = self.__dict__.setdefault("_counted_servers", {})
        now = dict(self._open_servers())
        gone = [tg_id for tg_id, address in counted.items()
                if now.get(tg_id) != address]
        for tg_id in gone:
            self._forget_counts(tg_id)
        counted.update(now)
        return gone

    def show_statistics_of_new_session(self):
        """A session was opened: nothing of the servers of before is left."""
        self._stream_counter_history = {}
        if not self.forget_former_servers():
            return
        if getattr(self, "_last_statistics", None):
            self.update_statistics_table(self._last_statistics)
        else:
            self.reset_statistics_table_structure()
        self.update_stream_statistics_table([])

    def prune_server_stats(self, server_address, tg_id):
        """Drop every cache + table cell belonging to a removed TGen.

        Called from menu_actions.remove_selected_server() so the stats
        view doesn't keep showing rows for a chassis the operator just
        removed. Without this, removed-server interfaces linger in the
        Interface Statistics + Stream Statistics tables for up to one
        full refresh cycle (and forever in the chart) because:

          1. `_pending_stats_data` is keyed by server_address — gets
             reset on the *next* fetch, not the current one.
          2. `_last_statistics` is the fallback cache used when the
             current poll returns empty for an interface — it would
             keep re-displaying the removed TG's rows indefinitely.
          3. `_iface_baselines` / `_stream_baselines` would skew Clear
             Stats math if the same TG iface name is re-added later
             on a different chassis.

        Best-effort — silently no-ops on attributes that don't exist
        on this MainWindow instance (some are lazily initialized).
        """
        tg_prefix = f"TG {tg_id} - " if tg_id is not None else None

        # 1. Pending fetch buffers
        try:
            self._pending_stats_data.pop(server_address, None)
            (getattr(self, "_live_ports", None) or {}).pop(
                server_address, None)
        except (AttributeError, TypeError):
            pass
        try:
            self._pending_stream_stats = [
                s for s in getattr(self, "_pending_stream_stats", [])
                if str(s.get("_tg_id", "")) != str(tg_id)
            ]
        except (AttributeError, TypeError):
            pass
        try:
            self._pending_poll_stream_stats = [
                s for s in getattr(self, "_pending_poll_stream_stats", [])
                if str(s.get("_tg_id", "")) != str(tg_id)
            ]
        except (AttributeError, TypeError):
            pass

        # 2. Persistent display caches
        if tg_prefix is not None:
            self._forget_counts(tg_id)

        # 3. self.streams is the source-of-truth dict for the Stream
        #    configuration table on the main page. It's keyed by port
        #    labels like "TG 1 - eth0" AND "TG 1 - Port: eth0" (two
        #    historical formats coexist). Without pruning here, removed-
        #    TG streams keep rendering in the stream table for the rest
        #    of the session.
        if tg_prefix is not None:
            try:
                streams = getattr(self, "streams", None)
                if isinstance(streams, dict):
                    # Match both "TG 1 - " and "TG 1 - Port: " forms
                    bare_prefix = f"TG {tg_id} - "
                    port_prefix = f"TG {tg_id} - Port: "
                    stale_ports = [
                        k for k in streams
                        if isinstance(k, str) and (k.startswith(bare_prefix) or k.startswith(port_prefix))
                    ]
                    for k in stale_ports:
                        streams.pop(k, None)
                    if stale_ports:
                        logger.info(
                            f"[STATS PRUNE] Dropped {len(stale_ports)} stream config entries for TG {tg_id}"
                        )
            except Exception as e:
                logger.debug(f"[STATS PRUNE] self.streams cleanup failed: {e}")

        # 4. Live throughput chart — drop iface lines so they vanish
        #    immediately rather than scrolling out over WINDOW_SEC.
        if tg_prefix is not None:
            try:
                chart = getattr(self, "live_throughput_chart", None)
                if chart is not None and hasattr(chart, "remove_iface_by_prefix"):
                    chart.remove_iface_by_prefix(tg_prefix)
            except Exception as e:
                logger.debug(f"[STATS PRUNE] chart prune failed: {e}")

        # 5. Force an immediate redraw with the pruned caches so the
        #    operator sees the rows disappear instantly (not 2-5 s
        #    later when the next refresh tick fires).
        #
        # Key subtlety: clear_statistics_table is a SOFT clear (zeros
        # cells, keeps columns) intended for the 'Clear Stats' button.
        # When pruning removes the last TG, we want a HARD reset that
        # actually wipes the column structure too — otherwise the
        # column headers "TG 0 - ens5np0" etc. linger forever showing
        # chassis that no longer exist. Use reset_statistics_table_structure
        # for that path instead.
        try:
            remaining_servers = getattr(self, "server_interfaces", None) or []
            if remaining_servers and hasattr(self, "_last_statistics") and self._last_statistics:
                self.update_statistics_table(self._last_statistics)
            else:
                self.reset_statistics_table_structure()
        except Exception:
            pass
        try:
            self.update_stream_statistics_table(
                getattr(self, "_pending_poll_stream_stats", [])
                or getattr(self, "_pending_stream_stats", [])
            )
        except Exception:
            pass
        # Refresh the main Streams config table so removed-TG rows disappear
        try:
            if hasattr(self, "_do_update_stream_table"):
                if hasattr(self, "_populating_table"):
                    self._populating_table = False
                self._do_update_stream_table()
            elif hasattr(self, "update_stream_table"):
                self.update_stream_table()
        except Exception as e:
            logger.debug(f"[STATS PRUNE] stream table refresh failed: {e}")

        logger.info(
            f"[STATS PRUNE] Removed TG {tg_id} ({server_address}) from stats caches + tables"
        )

    def _on_interfaces_fetched(self, server, data):
        """Handle interfaces data fetched from background worker."""
        interfaces = data.get("interfaces", [])
        tg_id = server.get("tg_id")
        server_address = server.get("address")

        if server.get("kept_offline"):
            return      # marked offline after the question
        server["online"] = True
        if server in self.failed_servers:
            self.failed_servers.remove(server)
        self.update_server_status_icon(server, True)
        # v0.5.382 (W4): server responded → reset any polling backoff.
        self._record_stats_success(server)
        
        # Store interfaces data for processing (use server address as key since dicts are unhashable)
        if server_address not in self._pending_stats_data:
            self._pending_stats_data[server_address] = {"server": server, "interfaces": [], "streams": []}
        self._pending_stats_data[server_address]["interfaces"] = interfaces
        # The tree's own list is as old as its last refresh. The L2 dialog
        # reads the link state from here.
        if interfaces:
            self._live_ports = {**(getattr(self, "_live_ports", None) or {}),
                                server_address: interfaces}
            if hasattr(self, "show_port_states"):
                self.show_port_states(server, interfaces)
    
    def _on_stream_stats_fetched(self, server, stream_stats):
        """Handle stream stats fetched from background worker."""
        tg_id = server.get("tg_id")
        server_address = server.get("address")
        
        # Add TG ID to each stream
        for stream in stream_stats:
            stream["_tg_id"] = tg_id
        
        # Store stream stats for processing (use server address as key since dicts are unhashable)
        if server_address not in self._pending_stats_data:
            self._pending_stats_data[server_address] = {"server": server, "interfaces": [], "streams": []}
        self._pending_stats_data[server_address]["streams"] = stream_stats
        self._pending_stats_data[server_address]["streams_answered"] = True
        self._pending_stream_stats.extend(stream_stats)
    
    # v0.5.382 (audit stats-W4): per-server polling backoff.
    #
    # Pre-fix, `fetch_and_update_statistics` + `poll_stream_stats`
    # both fire every 2s and iterate `online_servers` sequentially.
    # `StatisticsFetchWorker.run()` uses per-request timeouts of
    # 4s (interfaces) + 3s (streams) + 2s per latency-iface. On a
    # network partition affecting N TGens, EACH poll cycle stalls
    # for ≥3N seconds; the `isRunning()` guards at :911 and :1472
    # silently drop every subsequent 2s tick — no user-visible
    # partitioned-server state until the 30s health timer fires.
    #
    # Fix: track a per-server-address backoff. Each fetch_error
    # doubles the backoff (2→4→8→16→32→60s cap). Successful fetch
    # (interfaces_fetched OR stream_stats_fetched) resets to 0.
    # `_should_poll_server(server)` returns False while the server
    # is in backoff, so the poll skips it entirely — the worker
    # never dials, the panel never stalls.
    _STATS_BACKOFF_INITIAL_S = 2.0
    _STATS_BACKOFF_MAX_S = 60.0

    def _stats_backoff_state(self):
        """Lazy-init the per-server backoff tracker."""
        _state = getattr(self, "_stats_server_backoff", None)
        if not isinstance(_state, dict):
            self._stats_server_backoff = {}
            _state = self._stats_server_backoff
        return _state

    def _should_poll_server(self, server) -> bool:
        """True if this server is not currently in backoff."""
        try:
            import time as _time_mod
            _addr = server.get("address")
            if not _addr:
                return True
            _state = self._stats_backoff_state().get(_addr)
            if not _state:
                return True
            _next_ok_at = _state.get("next_ok_at", 0.0)
            return _time_mod.monotonic() >= _next_ok_at
        except Exception:
            return True

    def _record_stats_success(self, server):
        """Reset the per-server backoff on any successful fetch."""
        try:
            _addr = server.get("address")
            if not _addr:
                return
            _state = self._stats_backoff_state()
            if _addr in _state:
                del _state[_addr]
        except Exception:
            pass

    def _record_stats_failure(self, server):
        """Bump the per-server backoff on fetch error. Doubles up
        to _STATS_BACKOFF_MAX_S."""
        try:
            import time as _time_mod
            _addr = server.get("address")
            if not _addr:
                return
            _state = self._stats_backoff_state()
            _cur = _state.get(_addr, {})
            _delay = _cur.get("delay", self._STATS_BACKOFF_INITIAL_S)
            _new_delay = min(_delay * 2.0, self._STATS_BACKOFF_MAX_S)
            _state[_addr] = {
                "delay": _new_delay,
                "next_ok_at": _time_mod.monotonic() + _new_delay,
            }
            logger.debug(
                f"[STATS BACKOFF] {_addr}: next poll in {_new_delay:.1f}s"
            )
        except Exception as _bo_exc:
            logger.debug(f"[STATS BACKOFF] tracker update skipped: {_bo_exc}")

    def _on_fetch_error(self, server, error_message):
        """Handle fetch error from background worker."""
        server_address = server.get("address")
        logger.error(f"Stats fetch failed for {server_address}: {error_message}")
        server["online"] = False
        self.update_server_status_icon(server, False)
        if server not in self.failed_servers:
            self.failed_servers.append(server)
        # v0.5.382 (W4): bump backoff so the next poll cycle skips
        # this server for a while instead of re-stalling on the
        # same dead endpoint.
        self._record_stats_failure(server)
    
    def _rx_port(self, prefix, stream):
        """The port that receives a stream, "TG 0 - ens1f0". The sending server
        doesn't know a number for another server, but the stream here does."""
        port = stream.get("rx_interface") or stream.get("rx_port") or ""
        if elsewhere(port):
            return next((rx for key, streams in (getattr(self, "streams", None) or {}).items()
                         for one in streams if one.get("stream_id") == stream.get("stream_id")
                         for rx in [rx_of(one, key)] if on_other_server(key, rx)), "")
        port = port.split(":")[-1].strip()
        return f"{prefix}{port}" if port else ""

    def _count_run(self, prefix, stream, final=False):
        """Add what a stream has sent and received since the last look to the
        counts of its ports. ``final``: the server said that these are the last
        counts of the run. Returns (whether it is a new run, whether it runs,
        the port that receives, "TG 0 - ens1f0")."""
        ports = self.__dict__.setdefault("_port_counts", {})
        runs = self.__dict__.setdefault("_stream_runs", {})
        key = prefix + str(stream.get("stream_id"))
        running = str(stream.get("status") or "running").lower() == "running"
        now = [int(stream.get(count) or 0) for count in ("tx_count", "rx_count")]
        start = stream.get("started_at")
        before = runs.get(key)
        new_run = False
        if before and start and str(start) < str(before["start"] or ""):
            # The next run was seen first.
            run = before["former"] or {}
            if run.get("start") != start:
                run = before["former"] = {"start": start, "counts": [0, 0]}
        else:
            if before is None:
                new_run = running or str(start or "") > (
                    self.__dict__.get("_first_answers", {}).get(prefix, ""))
            else:
                # Without started_at: it runs, and did not at the last look.
                # After the final counts a smaller one is only an older look.
                new_run = start != before["start"] or (
                    running and not before.get("final")
                    and (now[0] < (before["counts"] or now)[0]
                         or not (start or before["running"])))
            run = runs[key] = dict(before or {"counts": now, "former": None},
                                   start=start, running=running)
            run["final"] = final or not new_run and run.get("final")
            if new_run:
                run["counts"] = [0, 0]
                run["former"] = before and dict(before, former=None)
        old = run["counts"] or now
        counted = run["counts"] = [max(pair) for pair in zip(old, now)]
        try:
            size = int(stream.get("frame_size", 64))
        except (ValueError, TypeError):
            size = 64
        rx_port = self._rx_port(prefix, stream)
        for port, count, size_count, more in (
                (f"{prefix}{stream.get('interface')}", "tx", "sent_bytes", counted[0] - old[0]),
                (rx_port, "rx", "received_bytes", counted[1] - old[1])):
            if more or running or new_run:
                counts = ports.setdefault(port, dict.fromkeys(
                    ("tx", "rx", "sent_bytes", "received_bytes"), 0))
                counts[count] += more
                counts[size_count] += more * size
        return new_run, running, rx_port

    def count_ended_runs(self, server_url, answer):
        """Stop and Apply answer with the last counts of the runs that they
        have ended. The statistics may only show the next run of a stream."""
        try:
            ended = answer.json()
            ended = (ended.get("stopped") or ended.get("restarted_streams") or []) + (
                ended.get("refused_streams") or [])      # ended, and could not start again
            first = self.__dict__.get("_first_answers", {})
            for tg_id, address in self._open_servers():
                prefix = f"TG {tg_id} - "
                for run in ended if address == server_url and prefix in first else ():
                    if run.get("started_at") and "tx_count" in run:
                        self._count_run(prefix, dict(run, status="Stopped"), final=True)
        except (ValueError, TypeError, AttributeError) as e:
            logger.debug(f"[STATS] no last counts in the answer: {e}")

    def _keep_port_counts(self, prefix, stream_stats, statistics, answered):
        """What a port sent and received, over all runs of its streams. The
        server lists what runs, or, when nothing does, what has stopped
        lately: the sum of that falls when one stream stops and jumps when the
        last one does. A run that ended before this client looked is left out."""
        ports = self.__dict__.setdefault("_port_counts", {})
        runs = self.__dict__.setdefault("_stream_runs", {})
        # The server's time of the first answer.
        first = self.__dict__.setdefault("_first_answers", {})
        if answered and prefix not in first:
            first[prefix] = max((str(stream.get(when) or "") for stream in stream_stats
                                 for when in ("started_at", "last_update", "updated_at")),
                                default="")
        listed = set()
        for stream in stream_stats:
            listed.add(prefix + str(stream.get("stream_id")))
            new_run, running, rx_port = self._count_run(prefix, stream)
            if str(stream.get("engine")).lower() == "rdma":
                rx_port = RDMA_PEER
            if rx_port and (running or new_run):    # or it ended since the last look
                link_ports(statistics, f"{prefix}{stream.get('interface')}", rx_port)
        if answered:
            for key, run in runs.items():
                if key.startswith(prefix):
                    run["listed"] = key in listed
                    # An older server leaves a stream out when it has ended.
                    run["running"] = run["running"] and run["listed"]
        # All ports: this server's streams can be received on another one,
        # which was at its counts of the last look until now.
        for iface, stats in statistics.items():
            stats.update(dict.fromkeys(("tx", "rx", "sent_bytes", "received_bytes"), 0))
            stats.update(ports.get(iface, {}))

    def _count_loss_from_stream_start(self, prefix, statistics, answered):
        """Packets Lost compares the counters of the ports of a stream. They
        run since the server booted, so take them from the last look before
        the stream, and keep the ports together when it has stopped."""
        idle = self.__dict__.setdefault("_idle_counts", {})
        pairs = self.__dict__.setdefault("_stream_pairs", {})
        baselines = self.__dict__.setdefault("_iface_baselines", {})
        look = self._stats_look
        ports = [iface for iface in statistics if iface.startswith(prefix)]
        all_in_use = {iface for iface in statistics if statistics[iface]["peer_ifaces"]}
        in_use = all_in_use.intersection(ports)
        were_in_use = self.__dict__.setdefault("_busy_ports", {}).get(prefix, set())
        if answered:
            self._busy_ports[prefix] = in_use
        before = dict(pairs)
        for iface in in_use:
            start = idle.pop(iface, None)
            group = linked_ports(
                iface, lambda port: before.get(port, {}).get("peer_ifaces", ()))
            if group.isdisjoint(were_in_use):
                # Nothing ran on these ports: count from the last look.
                if start:
                    baselines.setdefault(iface, {}).update(start)
                for port in group - all_in_use | {iface}:
                    pairs.pop(port, None)
            # What was counted stays, so the ports of before still belong to it.
            kept = pairs.get(iface, {})
            pairs[iface] = {key: statistics[iface][key] | kept.get(key, set())
                            for key in ("peer_ifaces", "sends_to")}
        for iface in ports:
            stats = statistics[iface]
            now = {key: stats[key] for key in ("phy_tx", "phy_rx")}
            if iface not in in_use and answered and any(now.values()):
                idle[iface] = dict(now, look=look, midway=False)
            stats.update(pairs.get(iface, {}))
            if (stats["peer_ifaces"] and any(now.values())
                    and "phy_tx" not in baselines.get(iface, {})):
                # First seen in the middle of a stream: count from here.
                baselines.setdefault(iface, {}).update(now, look=look, midway=True)

    def _on_stats_fetch_finished(self):
        """Process all fetched data and update UI when worker finishes."""
        # One number for all servers: Clear Stats begins them together.
        self._stats_look = getattr(self, "_stats_look", 0) + 1
        self.forget_former_servers()
        servers = self._open_servers()
        self._pending_stats_data = {
            address: data for address, data in self._pending_stats_data.items()
            if ((data.get("server") or {}).get("tg_id"), address) in servers}
        merged_statistics = {}
        all_stream_stats = []

        # Step 1: Process interfaces data from worker
        for server_address, data in self._pending_stats_data.items():
            server = data.get("server")
            tg_id = server.get("tg_id") if server else None
            interfaces = data.get("interfaces", [])
            
            for interface in interfaces:
                iface_name = f"TG {tg_id} - {interface['name']}"
                if iface_name in self.removed_interfaces:
                    continue

                merged_statistics[iface_name] = {
                    "status": interface.get("status", "N/A"),
                    "tx": 0,
                    "rx": 0,
                    "sent_bytes": 0,
                    "received_bytes": 0,
                    "send_fps": 0,
                    "receive_fps": 0,
                    "send_bps": 0,
                    "receive_bps": 0,
                    "errors": interface.get("errors", 0),
                    # v0.5.144: iface PHY counters from the server
                    # (post-v0.5.135 these are tx_packets_phy /
                    # rx_packets_phy on Mellanox NICs — wire-truth,
                    # not undercounted-by-sniffer). The loss row
                    # renderer pairs these across the streams'
                    # tx_iface ↔ rx_iface and displays a single
                    # pair-loss number on BOTH halves.
                    "phy_tx": int(interface.get("tx", 0) or 0),
                    "phy_rx": int(interface.get("rx", 0) or 0),
                    "refresh_seconds": interface.get("counters_refresh_seconds") or 0,
                    "peer_ifaces": set(),
                    "sends_to": set(),
                    # v0.5.139: per-iface cumulative loss aggregation.
                    # Retained for back-compat (other callers may
                    # still inspect them), but no longer used by the
                    # iface loss renderer — v0.5.144 uses phy_tx/rx +
                    # peer pairing instead.
                    "tx_for_loss": 0,
                    "rx_for_loss": 0,
                    "streams": {}
                }
        
        # Step 2: Process stream stats from worker
        for server_address, data in self._pending_stats_data.items():
            server = data.get("server")
            tg_id = server.get("tg_id") if server else None
            stream_stats = data.get("streams", [])
            
            logger.debug(f"[DEBUG STREAM STATS] Got {len(stream_stats)} stream(s) from {server_address}")
            # v0.5.404 (audit stats-U1 + U2, follow-up trace):
            # Q1 in v0.5.400 hoisted the aggregated call OUT of
            # _on_poll_finished (path B) — but path A (this
            # _on_stats_fetch_finished loop) STILL called it
            # per-server, causing the exact multi-TG flicker Q1
            # was meant to eliminate. Every iteration walked
            # stream_table, hit the "not in stat_map" branch for
            # streams belonging to OTHER TGs, and (with pre-U2
            # code) painted them red until the OTHER TG's
            # iteration corrected them. Fix: don't call
            # update_per_stream_statistics here; instead
            # accumulate into all_stream_stats and call it ONCE
            # after the loop (below) with the full merged list.
            all_stream_stats.extend(stream_stats)
            
            # Process stream statistics for merged_statistics
            for stream in stream_stats:
                tx_port = stream.get("interface")
                stream_name = stream.get("stream_name", "Unnamed")
                tx = stream.get("tx_count", 0)
                rx = stream.get("rx_count", 0)
                stream_id = stream.get("stream_id")
                flow_tracking = stream.get("flow_tracking_enabled", False)

                tx_iface = f"TG {tg_id} - {tx_port}"
                rx_iface = self._rx_port(f"TG {tg_id} - ", stream) or None

                # The server reports per-stream tx_rate / rx_rate already in
                # frames-per-second (delta-based, computed from successive
                # tracker reads). Use those for the rate columns; the prior
                # code used `tx_count // 10` and `tx_count * size * 8` which
                # are cumulative quantities, not rates — that produced
                # impossible values like "561 Gbps" on a 400G link.
                def _f(v, default=0.0):
                    try:
                        return float(v) if v is not None else default
                    except (ValueError, TypeError):
                        return default

                tx_rate = _f(stream.get("tx_rate"))  # fps
                rx_rate = _f(stream.get("rx_rate"))  # fps

                # TX aggregation
                if tx_iface in merged_statistics:
                    stream_entry = merged_statistics[tx_iface]["streams"].setdefault(stream_name, {})
                    stream_entry["tx_count"] = tx
                    stream_entry["rx_count"] = rx if flow_tracking else None
                    stream_entry["stream_id"] = stream_id
                    stream_entry["flow_tracking_enabled"] = flow_tracking

                    frame_size = stream.get("frame_size", 64)
                    try:
                        frame_size = int(frame_size)
                    except (ValueError, TypeError):
                        frame_size = 64

                    # Rates: use server's delta-computed tx_rate (fps) and
                    # derive bps from it. L2 frame bits = bytes * 8.
                    merged_statistics[tx_iface]["send_fps"] += tx_rate
                    merged_statistics[tx_iface]["send_bps"] += tx_rate * frame_size * 8

                    # v0.5.139: contribute this stream's TX/RX counts to
                    # the iface's loss totals. The TX side knows what was
                    # sent; we pair it with the same stream's rx at the
                    # rx_iface block below. The cumulative deltas persist
                    # after stream stop.
                    merged_statistics[tx_iface]["tx_for_loss"] += tx
                    if flow_tracking and isinstance(rx, int):
                        merged_statistics[tx_iface]["rx_for_loss"] += rx

                    # v0.4.6: DO NOT add rx_count / rx_rate into the
                    # TX-interface bucket. The pre-fix block did that
                    # under `if flow_tracking:` — operator-reported on
                    # svl-d-ai-srv04 that the TX iface's Received Frames /
                    # Receive Frame Rate columns ended up mirroring the
                    # RX iface (both columns showed identical 3,836 /
                    # 397.36 fps for a stream where TX iface =
                    # enp160s0f0np0 and RX iface = enp181s0f0np0).
                    # The TX iface did not actually receive those
                    # packets — the RX iface did. The RX-aggregation
                    # block below correctly attributes them.
                    # If tx_iface == rx_iface (loopback / single-port
                    # test), the RX-aggregation block runs against the
                    # same dict and adds RX exactly once — no
                    # double-count.

                # RX aggregation — the only place receive_fps / receive_bps
                # get added. _keep_port_counts() adds up the frames.
                if rx_iface and rx_iface in merged_statistics:
                    frame_size = stream.get("frame_size", 64)
                    try:
                        frame_size = int(frame_size)
                    except (ValueError, TypeError):
                        frame_size = 64

                    merged_statistics[rx_iface]["receive_fps"] += rx_rate
                    merged_statistics[rx_iface]["receive_bps"] += rx_rate * frame_size * 8

                    # v0.5.139: same loss totals on the RX-iface column so
                    # operators see the SAME "lost N packets" number under
                    # both ifaces of a back-to-back pair (the streams sent
                    # X, the peer received Y → lost X-Y, both sides agree).
                    merged_statistics[rx_iface]["tx_for_loss"] += tx
                    if flow_tracking and isinstance(rx, int):
                        merged_statistics[rx_iface]["rx_for_loss"] += rx

                    stream_entry = merged_statistics[rx_iface]["streams"].setdefault(stream_name, {})
                    stream_entry["rx_count"] = rx
                    stream_entry["stream_id"] = stream_id
                    stream_entry["flow_tracking_enabled"] = flow_tracking

            self._keep_port_counts(f"TG {tg_id} - ", stream_stats, merged_statistics,
                                   data.get("streams_answered", False))

        # After all of them: a stream can use the ports of two servers.
        for data in self._pending_stats_data.values():
            # Without its ports this look says nothing about which are in use.
            self._count_loss_from_stream_start(
                f"TG {(data.get('server') or {}).get('tg_id')} - ", merged_statistics,
                bool(data.get("streams_answered") and data.get("interfaces")))

        self._all_statistics = merged_statistics
        # Step 3: Filter by selected TGs (from checkboxes) AND currently selected TG in tree
        selected_tg_ids = {f"TG {s['tg_id']}" for s in self.selected_servers}
        
        # Also the servers selected in the tree, all of them: with two, only
        # the ports of the first were shown.
        if hasattr(self, "server_tree"):
            addresses = {(item.parent() or item).text(1)
                         for item in self.server_tree.selectedItems()}
            selected_tg_ids |= {f"TG {s['tg_id']}" for s in self.server_interfaces
                                if s.get("address") in addresses}

        filtered_statistics = {
            iface: stats for iface, stats in merged_statistics.items()
            if iface.split(" - ")[0] in selected_tg_ids
        }

        if filtered_statistics:
            for iface, stats in filtered_statistics.items():
                prev = self._last_statistics.get(iface, {}) if hasattr(self, "_last_statistics") else {}

                # Cumulative-counter preservation only. The kernel's tx_packets,
                # rx_packets, tx_bytes, rx_bytes monotonically grow while the
                # interface is up — if a single fetch happens to return 0
                # (server momentarily slow, partial response), reusing the
                # previous value avoids flicker. We do NOT preserve the four
                # *_fps / *_bps rate columns: rates are instantaneous, and the
                # natural value when traffic isn't flowing IS 0. Preserving
                # them was the bug that left "32 Mfps / 395 Gbps" visible
                # after the user clicked Stop.
                for key in ("tx", "rx", "sent_bytes", "received_bytes",
                           # v0.5.144: PHY counters drive the loss
                           # row — same monotonic invariant, same
                           # flicker-protection treatment.
                           "phy_tx", "phy_rx"):
                    if stats.get(key, 0) == 0 and prev.get(key, 0) > 0:
                        stats[key] = prev[key]

                # Merge previous stream stats
                prev_streams = prev.get("streams", {})
                if not stats["streams"]:
                    stats["streams"] = prev_streams.copy()
                else:
                    for sname, sdata in prev_streams.items():
                        if sname not in stats["streams"]:
                            stats["streams"][sname] = sdata

            self.update_statistics_table(filtered_statistics)
            self._last_statistics = filtered_statistics.copy()
            # Push a sample to the live chart — one bps value per interface.
            self._push_chart_sample(filtered_statistics)
        elif hasattr(self, "_last_statistics") and self._last_statistics:
            # Only update if we have meaningful statistics to display
            # Skip the "No new statistics" message to reduce console spam.
            #
            # Also: if all known TGens have been removed (server_interfaces
            # empty), don't render the stale _last_statistics — that was
            # what caused removed-chassis columns to linger forever
            # ("TG 0 - ens5np0" still visible after the last TG was
            # removed). Hard-reset the table structure instead.
            remaining = getattr(self, "server_interfaces", None) or []
            if not remaining:
                if hasattr(self, "reset_statistics_table_structure"):
                    self.reset_statistics_table_structure()
                else:
                    self.clear_statistics_table()
                self._last_statistics = {}
            else:
                self.update_statistics_table(self._last_statistics)
                # v0.5.400 (audit stats-Q2): the chart was drawing
                # a FLAT NON-ZERO LINE indefinitely after every
                # server died. Pre-fix, this re-pushed the last
                # observed `send_bps` values from `_last_statistics`
                # on every no-data tick — the chart interpreted
                # that as "traffic is still flowing at N pps"
                # forever, so the operator's throughput chart lied
                # about a wedged / partitioned server. Build a
                # zeroed copy in the same nested `{iface: {send_bps: 0, ...}}`
                # shape _push_chart_sample expects so the chart
                # line drops to 0 (accurate: no fresh data means
                # no known throughput).
                try:
                    _zeroed_stats = {}
                    for _ifn, _v in (self._last_statistics or {}).items():
                        if not isinstance(_v, dict):
                            continue
                        _copy = dict(_v)
                        _copy["send_bps"] = 0.0
                        _zeroed_stats[_ifn] = _copy
                    self._push_chart_sample(_zeroed_stats)
                except Exception as _chart_exc:
                    logger.debug(
                        f"[CHART] Q2 zero-push failed: {_chart_exc}"
                    )
        else:
            if hasattr(self, "reset_statistics_table_structure"):
                self.reset_statistics_table_structure()
            else:
                self.clear_statistics_table()
        
        # v0.5.404 (audit stats-U1 + U2, follow-up trace): the Q1
        # fix in v0.5.400 hoisted the aggregated
        # update_per_stream_statistics call out of _on_poll_finished
        # (path B) — but this _on_stats_fetch_finished (path A)
        # was left unchanged, so path A still called it per-server
        # inside the loop above. Every iteration painted OTHER TGs'
        # rows red via the "not in stat_map" branch. Net result: on
        # multi-TG rigs the flicker persisted despite Q1. Fix: also
        # aggregate here. Same shape Q1 used — one call with the
        # full merged list, then update_stream_statistics_table.
        all_stream_stats = self._without_removed_streams(all_stream_stats)
        try:
            self.update_per_stream_statistics(all_stream_stats)
        except Exception as _upps_exc:
            logger.error(
                f"[STATS] aggregated update_per_stream_statistics "
                f"(path A) failed: {_upps_exc}"
            )

        # Always update stream statistics table with all collected streams (even if empty, to clear table)
        logger.debug(f"[DEBUG STREAM STATS] Calling update_stream_statistics_table with {len(all_stream_stats)} stream(s)")
        self.update_stream_statistics_table(all_stream_stats)
        
        # Periodic refresh of the Streams table's Status column. The
        # ONLY thing on this table that changes due to a stats poll is
        # the col-0 Status icon — everything else is configuration.
        # Previously this called _do_update_stream_table() (full
        # setRowCount(0) + re-setItem of every cell), which interacted
        # badly with selection / inline-editing / display-derived key
        # lookups and produced the regression cascade fixed in
        # 0.2.51/.53/.54/.55. Now we surgically repaint just the rows
        # whose status changed, identified by stream_id — no rebuild,
        # no key reconstruction. Structural changes (add / edit /
        # remove / apply / start / stop) still call
        # _do_update_stream_table from their own code paths.
        try:
            if hasattr(self, "_refresh_stream_status_in_place"):
                self._refresh_stream_status_in_place()
            elif hasattr(self, "update_stream_table"):
                # Defensive fallback only if the in-place method is
                # missing for some reason (mixin not loaded).
                from PyQt5.QtCore import QTimer
                QTimer.singleShot(10, lambda: self.update_stream_table())
        except Exception as e:
            logger.error(f"[STATS ERROR] Failed to refresh stream status: {e}")

        offline_servers = [s for s in self.server_interfaces if s.get("online") is False]
        # Reduced debug output to prevent UI spam
        # print(f"[MENU DEBUG] Total servers: {len(self.server_interfaces)}")
        # print(f"[MENU DEBUG] Offline servers: {len(offline_servers)}")
        # print(f"[MENU DEBUG] Failed servers: {len(self.failed_servers)}")
        
        if offline_servers:
            # print(f"[MENU DEBUG] Found {len(offline_servers)} offline servers, enabling 'Make Server Online' menu")
            self.enable_make_server_online_menu()
        elif hasattr(self, 'make_server_online_action'):
            # print(f"[MENU DEBUG] All servers online, disabling 'Make Server Online' menu")
            self.make_server_online_action.setEnabled(False)
    
    def poll_stream_stats(self):
        # If worker is already running, skip this call to prevent overlapping
        if self._poll_worker and self._poll_worker.isRunning():
            return
        
        # Always poll from all online servers to get latest statistics
        servers_to_poll = []
        if hasattr(self, "server_interfaces"):
            servers_to_poll = [s for s in self.server_interfaces if s.get("online", True)]
        
        # Also include selected servers (checkboxes) if any
        if hasattr(self, "selected_servers") and self.selected_servers:
            for server in self.selected_servers:
                if server not in servers_to_poll:
                    servers_to_poll.append(server)
        
        # Also include TG from currently selected item in server tree
        if hasattr(self, "server_tree"):
            selected_items = self.server_tree.selectedItems()
            if selected_items:
                selected_item = selected_items[0]
                server_item = selected_item.parent() if selected_item.parent() else selected_item
                server_address = server_item.text(1)
                if server_address:
                    for server in self.server_interfaces:
                        if server.get("address") == server_address and server not in servers_to_poll:
                            servers_to_poll.append(server)
                            break
        
        # v0.5.382 (W4): drop servers in backoff before firing the
        # worker. Same rationale as fetch_and_update_statistics.
        servers_to_poll = [s for s in servers_to_poll
                           if self._should_poll_server(s)]

        if not servers_to_poll:
            # Only the dots can change. A rebuild every 2 s would be slow and
            # lose the place in the table.
            if hasattr(self, "_refresh_stream_status_in_place"):
                self._refresh_stream_status_in_place()
            return

        # Start background worker to fetch stream stats
        self._poll_worker = StatisticsFetchWorker(
            servers_to_poll,
            fetch_type="streams",
            connection_manager=getattr(self, 'connection_manager', None),
            udp_ports=latency_ports(getattr(self, "streams", None) or {})
        )
        # Permanent keepalive — see _keepalive_worker in menu_actions.py.
        if hasattr(self, "_keepalive_worker"):
            self._keepalive_worker(self._poll_worker)
        self._poll_worker.stream_stats_fetched.connect(self._on_poll_stream_stats_fetched)
        self._poll_worker.fetch_error.connect(self._on_poll_fetch_error)
        self._poll_worker.finished.connect(self._on_poll_finished)

        # Reset pending data
        self._pending_poll_stream_stats = []

        self._poll_worker.start()
    
    def _on_poll_stream_stats_fetched(self, server, stream_stats):
        """Handle stream stats fetched from poll worker.

        v0.5.400 (audit stats-Q1): pre-fix, this called
        `update_per_stream_statistics(stream_stats)` with ONLY the
        current server's streams. On multi-TG setups, every 2 s
        poll signal would then paint the OTHER TGs' rows red —
        their sids are absent from THIS server's stat_map, so the
        row hit the "not in stat_map" else branch at ~:1882 and
        was marked stopped/red until the OTHER server's signal
        arrived and repainted them green. Visible as a strobing
        red↔green flicker on non-focus TGs. Fix: only accumulate
        per-signal here; the aggregated
        `update_per_stream_statistics` call is now in
        `_on_poll_finished` (once, with ALL servers' streams
        merged) so every row is evaluated against the full stat_map.
        """
        tg_id = server.get("tg_id")
        for stream in stream_stats:
            stream["_tg_id"] = tg_id
            stream["_server"] = server.get("address")
        self._pending_poll_stream_stats.extend(stream_stats)
        # v0.5.382 (W4): server responded → reset backoff.
        self._record_stats_success(server)

    def _on_poll_fetch_error(self, server, error_message):
        """Handle poll fetch error."""
        # v0.5.382 (W4): bump per-server backoff so partitioned
        # servers don't stall subsequent 2s poll cycles. `pass` was
        # the pre-fix behavior — errors here are quiet-log-only,
        # but the stall came from re-dialing every 2s regardless.
        # It is offline whichever poll notices first: with only a pause for
        # both, it stayed green until the other one came to ask it.
        self._on_fetch_error(server, error_message)
    
    def _without_removed_streams(self, stream_stats):
        """Without the streams that the user has just removed: an answer may
        be older than that, or the server still stopping them. Streams that
        another client started stay."""
        now = _time.monotonic()
        known = {stream.get("stream_id")
                 for streams in self.streams.values() for stream in streams}
        removed = self.__dict__.setdefault("_removed_streams", {})
        for sid in getattr(self, "_known_streams", known) - known:
            removed[sid] = now
        self._known_streams = known
        for sid in [sid for sid in removed if sid in known]:
            del removed[sid]
        # The server lists a stream for 5 minutes after its end. When it runs
        # again after a while, another client has started it.
        return [s for s in stream_stats if s.get("stream_id") not in removed
                or (now - removed[s["stream_id"]] > 15
                    and str(s.get("status")).lower() == "running")]

    def _on_poll_finished(self):
        """Process polled stream stats and update UI when worker finishes."""
        # Both polls fill the table, so both leave out the same streams.
        servers = self._open_servers()
        _filtered = self._without_removed_streams([
            s for s in self._pending_poll_stream_stats
            if (s.get("_tg_id"), s.get("_server")) in servers])
        # Update stream statistics table
        logger.debug(f"[DEBUG STREAM STATS POLL] Calling update_stream_statistics_table with {len(_filtered)} stream(s)")
        self.update_stream_statistics_table(_filtered)
        # v0.5.400 (audit stats-Q1): single aggregated call with
        # ALL servers' streams merged. Fixes the multi-TG flicker
        # that made non-focus TG rows strobe red every 2 s while
        # the focus TG's signal was in flight (see the Q1 note in
        # _on_poll_stream_stats_fetched above). Use `_filtered`
        # (already scrubbed of client-removed ghost rows by the
        # X5 pass above) instead of the raw pending list.
        try:
            self.update_per_stream_statistics(_filtered)
        except Exception as _upps_exc:
            logger.error(
                f"[STATS] aggregated update_per_stream_statistics "
                f"failed: {_upps_exc}"
            )
    def update_per_stream_statistics(self, stream_stats):
        # print(f"[DEBUG] update_per_stream_statistics() called with {len(stream_stats)} entries")

        # v0.5.415 (audit stats-DD5): honor the operator's Pause
        # toggle here too. `update_statistics_table` (:2283) and
        # `update_stream_statistics_table` (:2578) both early-return
        # on `_refresh_paused`, but this method didn't — so clicking
        # Pause froze the two stats tables while the main streams-
        # config table's Status column kept flipping colors and
        # firing `update_stream_status()` (because this method's
        # writes bypass the pause gate). "Only the GUI freezes" was
        # only ~two-thirds true.
        if getattr(self, "_refresh_paused", False):
            return

        stat_map = {entry.get("stream_id"): entry for entry in stream_stats if entry.get("stream_id")}

        # v0.5.386 (audit stats-B5): pre-compute a stream_id →
        # (port_key, stream_dict) reverse index once per call.
        # Pre-fix, the loop at ~:1717 did a nested scan
        # `for p, lst in self.streams.items(): if any(s.get(
        # "stream_id") == stream_id_from_table for s in lst)` for
        # EVERY row × EVERY port × EVERY stream/port — O(rows ×
        # ports × streams). At 100 streams / port × 8 ports × N
        # rows = ~N × 800 comparisons per 2s tick. Reverse index
        # makes it O(rows) with O(1) lookup per row.
        _stream_id_index = {}  # {stream_id: (port_key, stream_dict)}
        try:
            for _p, _lst in self.streams.items():
                for _s in _lst:
                    _sid = _s.get("stream_id")
                    if _sid:
                        _stream_id_index[_sid] = (_p, _s)
        except Exception as _idx_exc:
            # If index build fails for any reason, fall back to the
            # legacy nested-scan path (unchanged below); the index
            # stays empty and lookups return None.
            logger.debug(f"[STATS B5] index build skipped: {_idx_exc}")
            _stream_id_index = {}

        self._show_streams_of_servers()
        # A server that is away says nothing about its streams.
        offline_tg_ids = {f"TG {s.get('tg_id')}" for s in getattr(self, "server_interfaces", [])
                          if not s.get("online", True)}

        # Track if any stream status changed
        status_changed = False

        for row in range(self.stream_table.rowCount()):
            stream_name_item = self.stream_table.item(row, 2)
            interface_item = self.stream_table.item(row, 1)

            if not stream_name_item or not interface_item:
                continue

            stream_name = stream_name_item.text().strip()
            interface = interface_item.text().strip()
            # Read the stream_id stash up front — used both for the iface
            # resolution below and for the per-stream match further down.
            stream_id_from_table = stream_name_item.data(Qt.UserRole)

            # Resolve the row to a streams[] key. The Streams table collapses
            # multiple streams sharing one port into a header row + "↳"
            # continuation rows; the continuation row's text is literally
            # "↳" with the real iface in the cell tooltip. This poll tick
            # was spamming "No match found for interface '↳'" every 2s on
            # any port with >1 stream until we taught it the layout.
            #
            # Three-tier resolution, same pattern as Edit/Remove:
            #   1. stream_id stashed on the name cell → walk self.streams
            #      to find the owning port.
            #   2. Continuation row → read iface from tooltip.
            #   3. Header row → match the visible text.
            matched_iface = None
            if stream_id_from_table:
                # v0.5.386 (audit stats-B5): O(1) lookup via
                # pre-built reverse index; fall through to the
                # nested-scan path only when the index is empty
                # (e.g. build-exception fallback).
                _hit = _stream_id_index.get(stream_id_from_table)
                if _hit is not None:
                    matched_iface = _hit[0]
                elif not _stream_id_index:
                    for p, lst in self.streams.items():
                        if any(s.get("stream_id") == stream_id_from_table for s in lst):
                            matched_iface = p
                            break

            if not matched_iface:
                # Continuation rows hide the iface in the tooltip.
                resolve_text = interface
                if resolve_text == "↳":
                    resolve_text = (interface_item.toolTip() or "").strip()
                resolve_text = find_port_key(self.streams, resolve_text) or resolve_text

                if resolve_text in self.streams:
                    matched_iface = resolve_text
                else:
                    base_interface = resolve_text.split('.')[0] if '.' in resolve_text else resolve_text
                    for k in self.streams:
                        port_key_normalized = k.replace("Port: ", "").split(" - ")[-1] if " - " in k else k
                        if port_key_normalized == base_interface or port_key_normalized == resolve_text:
                            matched_iface = k
                            break
                        if base_interface and (base_interface in port_key_normalized or port_key_normalized in base_interface):
                            matched_iface = k
                            break

            if not matched_iface:
                logger.info(f"[UPDATE STATS] No match found for interface '{interface}' in streams (available keys: {list(self.streams.keys())[:3]}...)")
                continue

            if matched_iface.split(" - ")[0] in offline_tg_ids:
                continue
            matched_streams = self.streams.get(matched_iface, [])

            # stream_id_from_table was already read above for the iface
            # resolution; reuse it here for the per-stream match.
            for stream in matched_streams:
                # Match by stream_id first (most reliable), then fall back to name
                stream_id = stream.get("stream_id")
                stream_name_match = stream.get("name") == stream_name or stream.get("protocol_selection", {}).get("name") == stream_name
                
                # Only update if stream_id matches OR (if no stream_id in table, match by name)
                if stream_id_from_table:
                    # If table has stream_id, use it for matching (most reliable)
                    if stream_id != stream_id_from_table:
                        continue
                elif not stream_name_match:
                    # If no stream_id in table, match by name (fallback)
                    continue
                
                old_status = stream.get("status", "stopped")
                
                # Get status from server response (this is the source of truth)
                server_status = None
                if stream_id and stream_id in stat_map:
                    stat_entry = stat_map[stream_id]
                    server_status = stat_entry.get("status", "Unknown").lower()
                    # Update stream object with latest statistics
                    stream["tx_count"] = stat_entry.get("tx_count", 0)
                    stream["rx_count"] = stat_entry.get("rx_count", 0)
                    stream["tx_rate"] = stat_entry.get("tx_rate", 0.0)
                    stream["rx_rate"] = stat_entry.get("rx_rate", 0.0)
                elif stream_id_from_table and stream_id_from_table in stat_map:
                    # If stream_id from table matches, use that
                    stat_entry = stat_map[stream_id_from_table]
                    server_status = stat_entry.get("status", "Unknown").lower()
                    stream["tx_count"] = stat_entry.get("tx_count", 0)
                    stream["rx_count"] = stat_entry.get("rx_count", 0)
                    stream["tx_rate"] = stat_entry.get("tx_rate", 0.0)
                    stream["rx_rate"] = stat_entry.get("rx_rate", 0.0)
                
                # v0.5.393 (audit streams J2 + J3): counter-advance override
                # + row-race safe status painting.
                #
                # J2 — trust advancing counters over the server's label:
                # If server_status says "stopped" but the tx_count or
                # rx_count we just received is HIGHER than the last one we
                # remembered for this sid, then packets are still flowing
                # and the stopped label is a lie (typically caused by the
                # server-side tracker drift the J1 fix guards against, or
                # by an in-flight poll landing between a real stop and the
                # DB catching up — either way, the counters don't lie).
                # Log the drift so we can trace it, then paint green.
                #
                # J3 — always pass stream_id= to update_stream_status so
                # v0.5.392 H1's row re-resolution kicks in. Bare row-index
                # calls survive fine when the table is still, but they
                # write the WRONG row's status when a rebuild has shifted
                # the row between capture and paint.
                sid_for_history = stream_id or stream_id_from_table
                # Start or Stop is on its way. A poll in that time brought
                # the last packets, and the yellow light turned green again.
                if sid_for_history in (self.__dict__.get("_in_flight_stream_ids") or ()):
                    break
                prev = getattr(self, "_stream_counter_history", None)
                if prev is None:
                    prev = {}
                    self._stream_counter_history = prev
                _tx_now = int(stream.get("tx_count", 0) or 0)
                _rx_now = int(stream.get("rx_count", 0) or 0)
                # At the first look nothing has advanced, whatever they say.
                _first_look = sid_for_history not in prev
                _prev_tx, _prev_rx = prev.get(sid_for_history, (_tx_now, _rx_now))
                _counters_advanced = (
                    sid_for_history is not None
                    and (_tx_now > _prev_tx or _rx_now > _prev_rx)
                )
                # Update history for next poll (only what the server said)
                if sid_for_history and server_status is not None:
                    prev[sid_for_history] = (_tx_now, _rx_now)

                # v0.5.405 (audit stats-W1): operator-stop pinning.
                # User reported the OPPOSITE flicker after v0.5.404 —
                # they clicked Stop, tx_worker really died, but the
                # row stayed GREEN. Root cause: J2 counter-advance
                # override wins over operator intent. The server can
                # race — one final in-flight stats batch shows
                # tx_count going up (still processing the last
                # samples from tx_worker before it exits) → J2 →
                # green. Or server_status briefly reports "running"
                # for one poll after the stop landed. Either way,
                # the operator's Stop click is ignored by the paint
                # pipeline. Fix: when stop_stream / stop_all /
                # _stop_stream_by_id fire, mark the sid in
                # _client_stopped_streams with a timestamp. For a
                # 15 s grace window, force red regardless of what
                # the poll says. `_pin_client_stop(sid)` is called
                # from every client-side stop path.
                import time as _time_mod
                _pinned = getattr(self, "_client_stopped_streams", None)
                if _pinned is None:
                    _pinned = {}
                    self._client_stopped_streams = _pinned
                # v0.5.410 (audit stream-AA1): pin is now
                # INDEFINITE. Old 15 s grace let the pin expire
                # even when the server never caught up — the
                # v0.5.409 trace showed exactly that: user stopped
                # stream 9ff9, pin expired at t+15s while server
                # still reported "running", _paint_green fired,
                # row went back to green. Now: pin persists until
                # either (a) start_stream / start_all_streams
                # explicitly clears it, or (b) the poll below sees
                # server confirm status="stopped" and clears it
                # (server caught up — safe to hand back).
                _GRACE_S = float("inf")
                _now_ts = _time_mod.monotonic()
                _pin_ts = _pinned.get(sid_for_history) if sid_for_history else None
                _pin_active = _pin_ts is not None
                # v0.5.409 (audit stream-diag): trace pin lookup
                # per-stream in the poll path — the #1 suspect if
                # a just-stopped row still paints green (mismatched
                # sid key would make _pin_ts=None here).
                if sid_for_history:
                    logger.debug(
                        f"[STATE-POLL] pin_lookup sid={sid_for_history} "
                        f"pin_ts={_pin_ts} pin_active={_pin_active} "
                        f"pin_dict_size={len(_pinned)}"
                    )
                if _pin_active:
                    # Force red inside grace window; ignore server
                    # state entirely. Log so operators can trace.
                    logger.debug(
                        f"[STATUS] sid={sid_for_history} in "
                        f"client-stop grace window "
                        f"({_now_ts - _pin_ts:.1f}s / {_GRACE_S}s) — "
                        f"forcing red regardless of server state"
                    )
                    stream["status"] = "stopped"
                    stream["tx_rate"] = 0.0
                    stream["rx_rate"] = 0.0
                    self.update_stream_status(
                        row, "red", stream_id=sid_for_history
                    )
                    new_status = "stopped"
                    if old_status != new_status:
                        status_changed = True
                    break  # done with this stream_id

                # v0.5.404 (audit stats-U1 + U2): hysteresis on
                # green→red transitions. Pre-fix, ANY single poll
                # where server_status=="stopped" AND counters
                # didn't advance flipped the row to red — even
                # though that's a common transient (server tracker
                # briefly drops during restart, poll batching, DB
                # write race, etc). Combined with the next poll's
                # "running" recovery, the operator saw a red↔green
                # strobe. Fix: track per-sid _stopped_confirm_count.
                # Only flip to red after N (=3) CONSECUTIVE polls
                # confirming stopped. Every green paint resets the
                # counter to 0. Real stops (operator clicks Stop,
                # tx_worker dies) still turn red within ~6 s (3 ×
                # 2 s poll interval) — imperceptibly slower than
                # before but eliminates the visible flicker.
                #
                # U1: the "absent from stat_map" else-branch used
                # to default to red. Now it defaults to "no change"
                # (keep whatever color the row already has) unless
                # we've seen enough consecutive absents to confirm
                # the stream really is gone.
                _STOPPED_CONFIRM_THRESHOLD = 3
                _confirms = getattr(self, "_stopped_confirm_count", None)
                if _confirms is None:
                    _confirms = {}
                    self._stopped_confirm_count = _confirms

                def _paint_green(_sid=sid_for_history, _row=row):
                    if _sid:
                        _confirms.pop(_sid, None)
                    stream["status"] = "running"
                    # v0.5.409 (audit stream-diag): trace every
                    # poll-driven green paint so we can see when a
                    # racing poll flips a just-stopped row back to
                    # running.
                    logger.debug(
                        f"[STATE-POLL] _paint_green sid={_sid} "
                        f"row={_row} — writing status='running'"
                    )
                    self.update_stream_status(_row, "green", stream_id=_sid)

                def _paint_red(_sid=sid_for_history, _row=row):
                    stream["status"] = "stopped"
                    stream["tx_rate"] = 0.0
                    stream["rx_rate"] = 0.0
                    # v0.5.409 (audit stream-diag): trace red paints
                    # from the poll path too — symmetrical to the
                    # green trace above.
                    logger.debug(
                        f"[STATE-POLL] _paint_red sid={_sid} "
                        f"row={_row} — writing status='stopped'"
                    )
                    self.update_stream_status(_row, "red", stream_id=_sid)

                def _accumulate_stopped_signal(_sid=sid_for_history):
                    """Bump the confirm counter for this sid; return
                    True when we've reached the threshold and it's
                    safe to actually paint red.

                    v0.5.415 (audit stats-DD11): dedupe rapid-fire
                    bumps from the same logical poll cycle. Pre-fix,
                    BOTH `_stats_worker` (`_on_stats_fetch_finished`)
                    AND `_poll_worker` (`_on_poll_finished`) called
                    `update_per_stream_statistics` every ~2 s, so
                    the counter tripped in ~4 s (2 events × 2 ticks
                    each) instead of the intended ~6 s (1 event × 3
                    ticks). Hysteresis window was 33% shorter than
                    the U2 docstring promised, re-opening the exact
                    flicker U2 was written to close. Now: refuse to
                    bump the same sid twice within `_MIN_BUMP_S`
                    (1.5 s), so back-to-back accumulator calls from
                    two workers on the same tick count as one."""
                    if not _sid:
                        return True
                    _MIN_BUMP_S = 1.5
                    _bump_ts = getattr(self, "_stopped_bump_ts", None)
                    if _bump_ts is None:
                        _bump_ts = {}
                        self._stopped_bump_ts = _bump_ts
                    _now_bump = _time_mod.monotonic()
                    _prev_bump = _bump_ts.get(_sid)
                    if _prev_bump is not None and (_now_bump - _prev_bump) < _MIN_BUMP_S:
                        # Same-cycle duplicate — don't double-count,
                        # but still report the current threshold state.
                        return _confirms.get(_sid, 0) >= _STOPPED_CONFIRM_THRESHOLD
                    _bump_ts[_sid] = _now_bump
                    _confirms[_sid] = _confirms.get(_sid, 0) + 1
                    return _confirms[_sid] >= _STOPPED_CONFIRM_THRESHOLD

                if server_status == "running":
                    new_status = "running"
                    _paint_green()
                elif server_status == "stopped":
                    if _counters_advanced:
                        # J2 override intact — counters prove the stream is
                        # still flowing, ignore the server's stale label.
                        try:
                            logger.warning(
                                f"[STATUS] Server says stopped but "
                                f"tx_count {_prev_tx}→{_tx_now}, "
                                f"rx_count {_prev_rx}→{_rx_now} for "
                                f"sid={sid_for_history} — trusting "
                                f"counters, painting green"
                            )
                        except Exception:
                            pass
                        new_status = "running"
                        _paint_green()
                    else:
                        # U2 hysteresis: server EXPLICITLY said stopped
                        # and counters didn't advance. Confirm this signal
                        # but don't flip red until we've seen N in a row.
                        # The first look at a stream needs no second one.
                        if _first_look or _accumulate_stopped_signal():
                            new_status = "stopped"
                            # v0.5.410 (audit stream-AA2): server
                            # has caught up and confirmed the sid
                            # is stopped. This is the hand-off
                            # signal — clear the client-stop pin
                            # so future polls don't need to force
                            # red. If server later flips back to
                            # "running" (a real re-start elsewhere,
                            # e.g. auto-restart) the row will
                            # follow, which is what we want.
                            try:
                                if sid_for_history and hasattr(self, "_clear_client_stop"):
                                    self._clear_client_stop(sid_for_history)
                            except Exception:
                                pass
                            _paint_red()
                        else:
                            # Suppress the flip for now; keep whatever
                            # color the row currently has.
                            new_status = old_status
                            logger.debug(
                                f"[STATUS] sid={sid_for_history} server "
                                f"reported stopped but confirm-count "
                                f"{_confirms.get(sid_for_history, 0)}/"
                                f"{_STOPPED_CONFIRM_THRESHOLD} — "
                                f"suppressing red flip"
                            )
                elif (stream_id and stream_id in stat_map) or (stream_id_from_table and stream_id_from_table in stat_map):
                    # Fallback: if status not provided but stream is in stats, assume running
                    new_status = "running"
                    _paint_green()
                else:
                    # U1: stream absent from stat_map. Common causes:
                    # (a) server response batch briefly omitted this sid;
                    # (b) partitioned server; (c) genuinely stopped.
                    # J2 override still fires when counters advanced.
                    # Otherwise: hysteresis-gate the red flip.
                    if _counters_advanced:
                        try:
                            logger.warning(
                                f"[STATUS] Stream sid={sid_for_history} "
                                f"absent from stat_map but counters "
                                f"advanced tx {_prev_tx}→{_tx_now}, "
                                f"rx {_prev_rx}→{_rx_now} — keeping "
                                f"green (transient absence)"
                            )
                        except Exception:
                            pass
                        new_status = "running"
                        _paint_green()
                    else:
                        if _accumulate_stopped_signal():
                            new_status = "stopped"
                            _paint_red()
                        else:
                            new_status = old_status
                            logger.debug(
                                f"[STATUS] sid={sid_for_history} absent "
                                f"from stat_map, counters didn't advance, "
                                f"confirm-count "
                                f"{_confirms.get(sid_for_history, 0)}/"
                                f"{_STOPPED_CONFIRM_THRESHOLD} — "
                                f"suppressing red flip (keeping "
                                f"'{old_status}')"
                            )
                
                if old_status != new_status:
                    status_changed = True
                break  # Only update the first matching stream
        
        # If status changed, refresh the entire stream table to show updated information
        if status_changed and hasattr(self, "update_stream_table"):
            # Use QTimer to avoid blocking
            from PyQt5.QtCore import QTimer
            QTimer.singleShot(0, lambda: self.update_stream_table())

    def _push_chart_sample(self, statistics):
        """Feed the live throughput chart from a merged-statistics dict.

        For each interface, push its current send_bps. The chart widget
        slides a 60s window and auto-scales Y, so just hand it raw bps.
        """
        chart = getattr(self, "live_throughput_chart", None)
        if chart is None or not isinstance(statistics, dict):
            return
        try:
            iface_to_bps = {}
            for iface_name, stats in statistics.items():
                if not isinstance(stats, dict):
                    continue
                # Only chart interfaces that actually have traffic flowing.
                # Avoids cluttering the legend with idle ports.
                bps = float(stats.get("send_bps") or 0.0)
                if bps > 0 or iface_name in chart._samples_iface_history():
                    iface_to_bps[iface_name] = bps
            chart.add_sample(iface_to_bps)
        except Exception as e:
            logger.debug(f"[CHART] sample push failed: {e}")

    def update_statistics_table(self, statistics):
        """Update the traffic statistics table with per-interface and per-stream stats."""
        # v0.2.99: pause-refresh gate. Same flag as the stream-stats
        # path checks; freezes both tables together so a screenshot
        # gets a consistent snapshot.
        if getattr(self, "_refresh_paused", False):
            return
        self.statistics_table.clearContents()

        def format_number(num):
            """Format number with commas for readability."""
            try:
                return f"{int(num):,}"
            except (ValueError, TypeError):
                return str(num)
        
        def format_bytes(bytes_val):
            """Format bytes with appropriate unit."""
            try:
                bytes_val = int(bytes_val)
                if bytes_val >= 1_000_000_000:
                    return f"{bytes_val / 1_000_000_000:.2f} GB"
                elif bytes_val >= 1_000_000:
                    return f"{bytes_val / 1_000_000:.2f} MB"
                elif bytes_val >= 1_000:
                    return f"{bytes_val / 1_000:.2f} KB"
                else:
                    return f"{bytes_val} B"
            except (ValueError, TypeError):
                return str(bytes_val)
        
        def format_rate(rate_val, unit="fps"):
            """Format rate with appropriate unit."""
            try:
                rate_val = float(rate_val)
                if unit == "bps":
                    if rate_val >= 1_000_000_000:
                        return f"{rate_val / 1_000_000_000:.2f} Gbps"
                    elif rate_val >= 1_000_000:
                        return f"{rate_val / 1_000_000:.2f} Mbps"
                    elif rate_val >= 1_000:
                        return f"{rate_val / 1_000:.2f} Kbps"
                    else:
                        return f"{rate_val:.2f} bps"
                else:  # fps
                    if rate_val >= 1_000_000:
                        return f"{rate_val / 1_000_000:.2f} Mfps"
                    elif rate_val >= 1_000:
                        return f"{rate_val / 1_000:.2f} Kfps"
                    else:
                        return f"{rate_val:.2f} fps"
            except (ValueError, TypeError):
                return str(rate_val)

        base_rows = [
            "Status", "Sent Frames", "Received Frames", "Sent Bytes", "Received Bytes",
            "Send Frame Rate (fps)", "Receive Frame Rate (fps)", "Send Bit Rate (bps)",
            "Receive Bit Rate (bps)", "Errors", "Packets Lost", "Loss %"
        ]

        total_rows = len(base_rows)
        self.statistics_table.setRowCount(total_rows)
        self.statistics_table.setColumnCount(len(statistics))

        self.statistics_table.setVerticalHeaderLabels(base_rows)
        for row in (10, 11):
            self.statistics_table.verticalHeaderItem(row).setToolTip(
                "Sent by one port of a stream and not received by the other,\n"
                "since the stream started or since Clear Stats.")
        header_labels = list(statistics.keys())
        self.statistics_table.setHorizontalHeaderLabels(header_labels)

        # Make sure column headers don't clip at narrow pane widths.
        # Use a per-column min width derived from the header text, and expose the
        # full interface name as a hover tooltip on the header.
        # NOTE: QFontMetrics off the header widget reports the *widget* font,
        # which is smaller than the bold 12px CSS-applied font we actually
        # render. Build a metrics object with the rendered font (12pt bold)
        # so the calc isn't undersized — that's what was clipping
        # "enp181s0f0np0" to "p181s0f0np" after the visibility bump.
        from PyQt5.QtGui import QFontMetrics
        header_view = self.statistics_table.horizontalHeader()
        header_font = QFont(header_view.font())
        header_font.setPointSize(max(header_font.pointSize(), 12))
        header_font.setBold(True)
        fm = QFontMetrics(header_font)
        for col, label in enumerate(header_labels):
            header_item = self.statistics_table.horizontalHeaderItem(col)
            if header_item is not None:
                header_item.setToolTip(label)
            # +36 for left/right padding + sort indicator + breathing room
            # (was +24 — too tight for the 13px body / 12px bold header pair).
            min_width = fm.horizontalAdvance(label) + 36
            self.statistics_table.setColumnWidth(col, max(min_width, 140))
        self._show_the_ports_wanted()

        # Per-interface baselines from the most recent Clear Stats click.
        # Subtract from cumulative columns so they appear to start from 0.
        iface_baselines = getattr(self, "_iface_baselines", {})

        def adjusted(iface_name, stats, key):
            try:
                v = int(stats.get(key, 0) or 0)
            except (ValueError, TypeError):
                v = 0
            base = iface_baselines.setdefault(iface_name, {})
            try:
                bv = int(base.get(key, 0) or 0)
            except (ValueError, TypeError):
                bv = 0
            # Counter-reset detection. The current cumulative can drop
            # below the captured baseline when:
            #   - the stream is stopped + restarted (tracker tx_count
            #     starts again from 0, sometimes from a different stream
            #     id but aggregated under the same iface);
            #   - the kernel netdev gets reset (interface flap);
            #   - the server restarts and re-derives counters.
            # When that happens, just plain "v - bv" stays negative
            # forever (clamped at 0) until the new cumulative grows
            # past the old baseline — which can take ages on a fresh
            # stream. Detect the reset and re-baseline to v so the
            # display starts counting up from 0 again.
            if v < bv:
                base[key] = v
                return 0
            return v - bv

        for col, (iface_name, stats) in enumerate(statistics.items()):
            # (0) Status - with color coding
            status = stats.get("status", "N/A")
            status_item = QTableWidgetItem(status)
            if status.lower() == "up":
                status_item.setForeground(QColor("#10b981"))  # Green
            elif status.lower() == "down":
                status_item.setForeground(QColor("#ef4444"))  # Red
            else:
                status_item.setForeground(QColor("#6b7280"))  # Gray
            status_item.setFont(QFont("", 12, QFont.Bold))
            self.statistics_table.setItem(0, col, status_item)

            # (1) Sent Frames (baseline-subtracted)
            tx_item = QTableWidgetItem(format_number(adjusted(iface_name, stats, "tx")))
            tx_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self.statistics_table.setItem(1, col, tx_item)

            # (2) Received Frames (baseline-subtracted)
            rx_item = QTableWidgetItem(format_number(adjusted(iface_name, stats, "rx")))
            rx_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self.statistics_table.setItem(2, col, rx_item)

            # (3) Sent Bytes (baseline-subtracted)
            sent_bytes_item = QTableWidgetItem(format_bytes(adjusted(iface_name, stats, "sent_bytes")))
            sent_bytes_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self.statistics_table.setItem(3, col, sent_bytes_item)

            # (4) Received Bytes (baseline-subtracted)
            recv_bytes_item = QTableWidgetItem(format_bytes(adjusted(iface_name, stats, "received_bytes")))
            recv_bytes_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self.statistics_table.setItem(4, col, recv_bytes_item)
            
            # The four rate rows are the operationally-critical ones —
            # bold them and tint TX values blue so live throughput jumps
            # off the page even at a glance from across the room.
            rate_send_color = QColor("#1d4ed8")  # blue for TX rates
            rate_recv_color = QColor("#111827")  # darker neutral for RX

            # (5) Send Frame Rate
            send_fps_item = QTableWidgetItem(format_rate(stats.get("send_fps", 0), "fps"))
            send_fps_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            send_fps_item.setFont(QFont("Monaco, Consolas, monospace", 12, QFont.Bold))
            send_fps_item.setForeground(rate_send_color)
            self.statistics_table.setItem(5, col, send_fps_item)

            # (6) Receive Frame Rate
            recv_fps_item = QTableWidgetItem(format_rate(stats.get("receive_fps", 0), "fps"))
            recv_fps_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            recv_fps_item.setForeground(rate_recv_color)
            self.statistics_table.setItem(6, col, recv_fps_item)

            # (7) Send Bit Rate
            send_bps_item = QTableWidgetItem(format_rate(stats.get("send_bps", 0), "bps"))
            send_bps_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            send_bps_item.setFont(QFont("Monaco, Consolas, monospace", 12, QFont.Bold))
            send_bps_item.setForeground(rate_send_color)
            self.statistics_table.setItem(7, col, send_bps_item)

            # (8) Receive Bit Rate
            recv_bps_item = QTableWidgetItem(format_rate(stats.get("receive_bps", 0), "bps"))
            recv_bps_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            recv_bps_item.setForeground(rate_recv_color)
            self.statistics_table.setItem(8, col, recv_bps_item)
            
            # (9) Errors (baseline-subtracted) - with color coding
            # The card counts since it was set up. The other rows begin with
            # this client, and old errors beside them looked like new ones.
            iface_baselines.setdefault(iface_name, {}).setdefault(
                "errors", stats.get("errors", 0) or 0)
            errors = adjusted(iface_name, stats, "errors")
            errors_item = QTableWidgetItem(format_number(errors))
            errors_item.setToolTip(
                "Errors since this client first saw the port, or since Clear Stats.\n"
                f"The port counts {format_number(int(stats.get('errors', 0) or 0))} since it was set up.")
            errors_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            if errors > 0:
                errors_item.setForeground(QColor("#ef4444"))  # Red for errors
            self.statistics_table.setItem(9, col, errors_item)

            # (10) Packets Lost — v0.5.144 rewrite: ground-truth iface
            # loss on PHY counters + cross-iface pair detection.
            #
            # v0.5.139 used `tx_for_loss / rx_for_loss` aggregated
            # from per-stream tx_count / rx_count. That's wrong: the
            # stream's rx_count comes from the RX engine (scapy
            # sniffer / DPDK rx_worker) which DROPS under line-rate
            # blast — operator reported 824M "lost" out of 830M when
            # the wire actually delivered ~820M. The iface PHY
            # counters (post-v0.5.135) see real frames on the wire.
            #
            # Each iface knows its peer ifaces (see link_ports()). All
            # that belong together show the same number.
            # v0.5.172: subtract the Clear-Stats PHY baseline so
            # the Lost / Loss % columns reflect "delta since the
            # button was clicked", consistent with every other
            # cumulative column. `_iface_baselines` is populated by
            # `clear_cached_statistics`; empty when Clear hasn't
            # been clicked, in which case max(0, raw - 0) = raw and
            # behaviour is unchanged.
            baselines = getattr(self, "_iface_baselines", {}) or {}
            peers = stats.get("peer_ifaces") or set()

            # A port can send to several ports, so take all that streams
            # connect: what the senders sent, less what the receivers received.
            # v0.5.145: look them up in this method's own `statistics`.
            group = linked_ports(iface_name, lambda name: (
                statistics.get(name) or {}).get("peer_ifaces") or ())
            receivers = {name for port in group for name in
                         (statistics.get(port) or {}).get("sends_to") or ()}
            sent = received = 0
            for peer_name in group:
                peer = statistics.get(peer_name) or {}
                # Without the peer's baseline Clear Stats has no effect here.
                peer_base = baselines.get(peer_name, {})
                if peer.get("sends_to"):
                    sent += max(0, int(peer.get("phy_tx", 0) or 0)
                                - int(peer_base.get("phy_tx", 0) or 0))
                if peer_name in receivers:
                    received += max(0, int(peer.get("phy_rx", 0) or 0)
                                    - int(peer_base.get("phy_rx", 0) or 0))
            lost, loss_pct_iface = compute_iface_pair_loss(sent, received, 0, 0)

            # A count that began in the middle of a stream lacks what the
            # other ports have counted before.
            bases = [baselines.get(name, {}) for name in group]
            midway = max((base["look"] for base in bases if base.get("midway")),
                         default=0)
            not_known = ""
            if RDMA_PEER in group:
                not_known = ("Not known: RDMA sends from this port as well, and its peer counts "
                             "for itself.\nLoss % in Stream Statistics is that of each stream.")
            elif any(name not in statistics for name in group):
                not_known = ("Not known: a stream uses a port that is hidden "
                             "here or gone.")
            elif any(statistics[name].get("status") == "DPDK" for name in group):
                not_known = ("Not known: DPDK has a port of the stream, and "
                             "Linux does not count there.")
            elif any(base.get("look", 0) < midway for base in bases):
                not_known = ("Not known: the counts of these ports did not "
                             "begin together.\nClear Stats begins them again.")
            elif any(statistics[name].get("refresh_seconds") for name in group):
                # Compared with a card that counts live, the number jumped
                # by what is sent in that time.
                not_known = ("Not known: a card of the streams refreshes its counters only every few "
                             "seconds.\nLoss % in Stream Statistics is exact.")
            elif not sent and any(statistics[name].get("sends_to") and statistics[name].get("tx")
                                  for name in group):
                not_known = "Not known: the card that sends does not count its packets."

            # When neither this iface nor any peer has TX activity,
            # the loss row is meaningless — show em-dashes. This
            # avoids the historical "100% loss on pure-RX ifaces"
            # confusion. A port without a stream has nothing to compare:
            # what it sent and what it received are not the same packets.
            has_traffic = bool(peers) and sent > 0 and not not_known
            lost_text = format_number(lost) if has_traffic else "—"
            lost_item = QTableWidgetItem(lost_text)
            lost_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            if has_traffic and lost > 0:
                lost_item.setForeground(QColor("#ef4444"))  # red — same as errors
            lost_item.setToolTip(not_known)
            self.statistics_table.setItem(10, col, lost_item)

            # (11) Loss % — same source numbers, formatted as percent.
            if has_traffic:
                loss_text = f"{loss_pct_iface:.2f}%"
            else:
                loss_pct_iface = 0.0
                loss_text = "—"
            loss_pct_item = QTableWidgetItem(loss_text)
            loss_pct_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            # Same color scale as the stream-stats Loss % cell for
            # consistency: >50% red, >10% amber, >0% muted dark.
            if loss_pct_iface > 50:
                loss_pct_item.setForeground(QColor("#ef4444"))
                loss_pct_item.setFont(QFont("", 11, QFont.Bold))
            elif loss_pct_iface > 10:
                loss_pct_item.setForeground(QColor("#f59e0b"))
            elif loss_pct_iface > 0:
                loss_pct_item.setForeground(QColor("#374151"))
            loss_pct_item.setToolTip(not_known)
            self.statistics_table.setItem(11, col, loss_pct_item)

        # print(f"✅ Traffic statistics updated: {len(statistics)} interfaces, {max_streams} max streams.")

    def _why_not_counted(self, stream_id, told=None, rdma=False):
        """Why nothing is counted for a stream without a loss, for the user.
        ``told``: what the server says about it. "" when this client doesn't
        have the stream: then the server's word."""
        if rdma:
            return "Not counted: RDMA tells one result for both ends, when the test has ended."
        if told:
            return f"Loss is not measured: {told}."
        for port, streams in (getattr(self, "streams", None) or {}).items():
            for one in streams:
                if stream_id and one.get("stream_id") == stream_id:
                    return why_no_loss(port, rx_of(one, port), one) or (
                        f"Loss is not measured: TG {split_port(port)[0]} runs an older netgen that "
                        "can't have another server count. Upgrade it."
                        if counted_elsewhere(one, port) else
                        "Not counted: Loss (Flow Tracking) is off for this stream.")
        return ""

    def _why_slower_than_wanted(self, stream):
        """For a stream that has stayed well below its rate for a while. Else ""."""
        since = self.__dict__.setdefault("_slow_since", {})
        key, wanted, rate = (stream.get(k) for k in ("stream_id", "rate_wanted", "tx_rate"))
        if (not wanted or rate is None or stream.get("all_sent") or stream.get("last_error")
                or str(stream.get("status")).lower() != "running"
                or wanted - rate <= max(2, wanted / 10)):
            since.pop(key, None)
            return ""
        if _time.monotonic() - since.setdefault(key, _time.monotonic()) < self.SLOW_AFTER_S:
            return ""       # it has only begun, or the server was busy for a moment
        return (f"It should send {wanted:,.0f} packets/s.\n" + (
            "What counts the received packets does not keep up, and the stream waits for it.\n"
            "Without \"Measure loss\" it is faster, and with DPDK much faster."
            if stream.get("held_back") else
            "Scapy can't send faster on this server now. DPDK can."))

    def _stream_stats_column_resized(self, column, _old, _new):
        if not self._stream_stats_sizing:
            self._stream_stats_by_hand.add(column)

    def _widen_stream_stats_columns(self):
        """The first row comes when little is sent: "239,8…" was all that stood
        there of a count later. A column only grows, so that nothing jumps, and
        one that the user has set stays."""
        table = self.stream_statistics_table
        self._stream_stats_sizing = True
        for column in range(table.columnCount()):
            needs = table.sizeHintForColumn(column) + 6
            if column not in self._stream_stats_by_hand and needs > table.columnWidth(column):
                table.setColumnWidth(column, needs)

    def update_stream_statistics_table(self, stream_stats_list):
        """Update the stream statistics table with detailed per-stream information."""
        # Clear Stats counts from these values. By stream, because one of the
        # two polls brings only the streams that the table shows.
        if not getattr(self, "_last_stream_stats", None):
            self._last_stream_stats = {}
        for s in stream_stats_list or []:
            if s.get("stream_id"):
                self._last_stream_stats[s["stream_id"]] = s

        if not hasattr(self, "stream_statistics_table") or self.stream_statistics_table is None:
            logger.debug(f"[DEBUG STREAM STATS] stream_statistics_table not found or not initialized")
            return

        # v0.2.99: pause-refresh gate. The polling timers in main.py
        # keep firing (cheap) but we skip the rebuild so the table
        # contents stay frozen while the operator grabs a screenshot.
        if getattr(self, "_refresh_paused", False):
            return

        # Set column count first (13 columns: Engine between Interface and
        # TX Count; TX Bit Rate / RX Bit Rate inserted after the pps Rate
        # columns so the live throughput readout matches the Interface
        # Statistics tab without flipping tabs; Latency (μs) inserted after
        # RX Bit Rate, populated from /api/latency/stats per interface).
        try:
            # v0.2.99: capture sort state + disable sorting BEFORE the
            # rebuild. setSortingEnabled(True) makes Qt re-sort on every
            # subsequent setItem call — that scramble is the bug v0.2.92
            # fixed for the Devices tables; same fix applies here.
            _sort_state = capture_sort_state(self.stream_statistics_table)
            _was_sorting = self.stream_statistics_table.isSortingEnabled()
            self.stream_statistics_table.setSortingEnabled(False)

            self.stream_statistics_table.setColumnCount(13)
            self.stream_statistics_table.setHorizontalHeaderLabels([
                "Stream Name", "Interface", "Engine", "TX Count", "RX Count",
                "TX Rate", "RX Rate", "TX Bit Rate", "RX Bit Rate",
                "Latency (μs)", "Loss %", "Status", "Flow Tracking",
            ])

            self.stream_statistics_table.setRowCount(0)
        except Exception as e:
            logger.debug(f"[DEBUG STREAM STATS] Error initializing stream_statistics_table: {e}")
            return
        
        if not stream_stats_list:
            logger.debug(f"[DEBUG STREAM STATS] stream_stats_list is empty")
            # v0.5.415 (audit stats-DD6): an empty response is
            # STILL a successful poll — the operator's "is the
            # pipeline fresh?" signal should tick. Pre-fix, a
            # server with zero streams left the chip frozen at
            # the timestamp of the last non-empty poll, making
            # the operator think polling was wedged 10 minutes
            # later when it wasn't. Bump the chip before bailing.
            try:
                self._update_last_refresh_chip()
            except Exception:
                pass
            return

        logger.debug(f"[DEBUG STREAM STATS] Updating table with {len(stream_stats_list)} stream(s)")

        # v0.5.382 (audit stats-W5): TTL-based prune of per-stream
        # caches. Pre-fix, `_stream_baselines` (built up by the
        # loop below at :2069) and `_latched_loss_pct` (:2145,
        # :2180) added an entry for every stream ID EVER seen and
        # never evicted anything — over days of use on a client
        # left running through many create/delete cycles both
        # dicts grew unbounded (UUID-shaped keys are ~40 B each
        # plus dict overhead, so 100k stream churn ~= 8 MB of dead
        # cache the operator would never notice until the client
        # started swapping).
        #
        # Strategy:
        #   1. On every poll response, refresh a `_stream_last_seen`
        #      timestamp for every stream_id present.
        #   2. When either cache exceeds _STREAM_CACHE_SOFT_CAP,
        #      drop entries whose last-seen is older than
        #      _STREAM_CACHE_TTL_S (default 30 min). This preserves
        #      the Spirent-style loss latch for recently-stopped
        #      streams (operator can still see the final loss for
        #      up to 30 min after the stream stops).
        #
        # Latch semantics preserved: `_latched_loss_pct` is only
        # evicted when the stream has been absent from responses
        # for >30 min, which is well past the operator's normal
        # "look at the panel after the test" window.
        _STREAM_CACHE_SOFT_CAP = 1000
        _STREAM_CACHE_TTL_S = 30 * 60
        _last_seen = getattr(self, "_stream_last_seen", None)
        if not isinstance(_last_seen, dict):
            self._stream_last_seen = {}
            _last_seen = self._stream_last_seen
        try:
            import time as _time_mod
            _now = _time_mod.monotonic()
            for _s in stream_stats_list:
                _sid_touch = _s.get("stream_id")
                if _sid_touch:
                    _last_seen[_sid_touch] = _now
            # Only walk the caches when they exceed the soft cap
            # (cheap no-op in the small-N common case).
            _baselines_dict = getattr(self, "_stream_baselines", None)
            _latched_dict = getattr(self, "_latched_loss_pct", None)
            # v0.5.400 (audit stats-Q5): _stream_counter_history was
            # added in v0.5.393 J2/J3 for the counter-advance override
            # but was never wired into this TTL sweep, so it grew
            # unboundedly on long-lived clients — 40 B × N unique
            # stream_ids forever. Fold it in here so it evicts on the
            # same trigger as the other per-sid caches.
            _counter_hist_dict = getattr(self, "_stream_counter_history", None)
            # v0.5.405 (audit stats-W5): also prune the client-stop
            # pin dict alongside the other per-sid caches so a
            # long-running client doesn't leak entries for streams
            # that were stopped-then-deleted.
            _pinned_dict = getattr(self, "_client_stopped_streams", None)
            _last_dict = self._last_stream_stats
            _need_prune = (
                (isinstance(_baselines_dict, dict) and len(_baselines_dict) > _STREAM_CACHE_SOFT_CAP)
                or (isinstance(_latched_dict, dict) and len(_latched_dict) > _STREAM_CACHE_SOFT_CAP)
                or (isinstance(_counter_hist_dict, dict) and len(_counter_hist_dict) > _STREAM_CACHE_SOFT_CAP)
                or (isinstance(_pinned_dict, dict) and len(_pinned_dict) > _STREAM_CACHE_SOFT_CAP)
                or len(_last_dict) > _STREAM_CACHE_SOFT_CAP
            )
            if _need_prune:
                _evict_before = _now - _STREAM_CACHE_TTL_S
                _stale = {sid for sid, ts in _last_seen.items()
                          if ts < _evict_before}
                for _sid_e in _stale:
                    if isinstance(_baselines_dict, dict):
                        _baselines_dict.pop(_sid_e, None)
                    if isinstance(_latched_dict, dict):
                        _latched_dict.pop(_sid_e, None)
                    if isinstance(_counter_hist_dict, dict):
                        _counter_hist_dict.pop(_sid_e, None)
                    if isinstance(_pinned_dict, dict):
                        _pinned_dict.pop(_sid_e, None)
                    _last_dict.pop(_sid_e, None)
                    _last_seen.pop(_sid_e, None)
                if _stale:
                    logger.debug(
                        f"[STATS] Pruned {len(_stale)} stale stream "
                        f"cache entries (>{_STREAM_CACHE_TTL_S//60}m old)"
                    )
        except Exception as _prune_exc:
            logger.debug(f"[STATS] Cache prune skipped: {_prune_exc}")
        
        def format_number(num):
            """Format number with commas for readability."""
            try:
                return f"{int(num):,}"
            except (ValueError, TypeError):
                return str(num)
        
        def format_rate(rate_val):
            """Format rate with appropriate unit.

            v0.5.400 (audit stats-Q3): pre-fix, any TypeError /
            ValueError from a malformed server payload returned
            "0.00 pps" — visually indistinguishable from an
            actively-running stream that's producing zero packets
            or from a genuinely idle stream. Operator saw a
            running stream as idle and had no signal to
            investigate. Also `rate_val is None` (which happens
            legitimately when the server hasn't populated tx_rate
            yet — no delta available) is different from a genuine
            zero. Distinguish:
              * None or parse failure → "—" (muted "unknown",
                matches placeholder used elsewhere for missing).
              * Genuine 0.0 → "0.00 pps" (accurate — idle stream).
              * Otherwise → formatted rate.
            """
            if rate_val is None:
                return "—"
            try:
                rate_val = float(rate_val)
            except (ValueError, TypeError) as e:
                logger.debug(f"[DEBUG STREAM STATS] Error formatting rate {rate_val}: {e}")
                return "—"
            if rate_val == 0.0:
                return "0.00 pps"
            if rate_val >= 1_000_000:
                return f"{rate_val / 1_000_000:.2f} Mpps"
            elif rate_val >= 1_000:
                return f"{rate_val / 1_000:.2f} Kpps"
            else:
                return f"{rate_val:.2f} pps"
        
        # Process all streams from all servers
        all_streams = []
        for stream in stream_stats_list:
            stream_name = stream.get("stream_name", "Unnamed")
            interface = stream.get("interface", "N/A")
            sid = stream.get("stream_id")
            sb = (getattr(self, "_stream_baselines", None) or {}).get(sid) or {}
            try:
                raw_tx = int(stream.get("tx_count", 0) or 0)
            except (ValueError, TypeError):
                raw_tx = 0
            try:
                raw_rx = int(stream.get("rx_count", 0) or 0)
            except (ValueError, TypeError):
                raw_rx = 0
            # Subtract the Clear Stats baseline. A new run starts from 0 again,
            # but the late answer of the slower poll is not one.
            if sb and stream.get("_asked_at", 0) >= sb["_asked_at"]:
                if stream.get("started_at") != sb["run"] or raw_tx < sb["sent"]:
                    sb.clear()
                elif raw_rx < sb["received"]:
                    sb["rx_count"] = 0
                StreamLoss.settle(sb, stream)
            tx_count = max(0, raw_tx - sb.get("tx_count", 0))
            rx_count = max(0, raw_rx - sb.get("rx_count", 0))
            # Packets that were on their way at the click came after it.
            late = min(rx_count - tx_count, sb.get("on_way", 0))
            if late > 0:
                sb["rx_count"] += late
                sb["on_way"] -= late
                rx_count -= late
            if sb.get("numbers"):       # the receiver can count before the sender
                rx_count = min(rx_count, tx_count)
            # Handle tx_rate and rx_rate - they may be None, 0.0, or a float
            tx_rate = stream.get("tx_rate")
            if tx_rate is None:
                tx_rate = 0.0
            rx_rate = stream.get("rx_rate")     # None: the server doesn't know it
            
            # Debug: log rates for troubleshooting
            if tx_rate and tx_rate > 0:
                logger.debug(f"[DEBUG STREAM STATS] Stream '{stream_name}': tx_rate={tx_rate} pps")
            if rx_rate and rx_rate > 0:
                logger.debug(f"[DEBUG STREAM STATS] Stream '{stream_name}': rx_rate={rx_rate} pps")
            if tx_rate == 0.0 and not rx_rate:
                logger.debug(f"[DEBUG STREAM STATS] Stream '{stream_name}': Both rates are 0.0 (tx_count={tx_count}, rx_count={rx_count})")
            flow_tracking = stream.get("flow_tracking_enabled", False)
            status = stream.get("status", "Unknown")
            stream_id = stream.get("stream_id", "")
            tg_id = stream.get("_tg_id")  # Get TG ID from stream (added during collection)
            
            # Calculate loss percentage. None is a dash: not known (yet).
            # Kept by stream, so the last value stays when a stream has ended.
            loss_pct = None
            loss_sure, loss_low, loss_tip = True, None, ""
            if flow_tracking and stream.get("loss_not_known"):
                # The other server counts it no more, or does not say it now.
                loss_tip = f"The loss is not known: {stream['loss_not_known']}."
            elif flow_tracking and stream_id:
                if getattr(self, "_latched_loss_pct", None) is None:
                    self._latched_loss_pct = {}
                loss = self._latched_loss_pct.setdefault(stream_id, StreamLoss())
                loss_pct, loss_sure, loss_tip = loss.read(
                    stream, tx_count, rx_count,
                    raw_tx - raw_rx - sb.get("lost", 0), sb.get("ahead", 0),
                    sb.get("numbers"), sb.get("at_once"))
                loss_low = loss.low
                where = explain(stream.get("rx_card"), stream.get("rx_interface") or interface,
                                raw_tx, raw_rx) if loss_pct else ""
                if where:
                    loss_tip = f"{loss_tip}\n\n{where}"
                if loss_pct and (where or loss.too_slow) and stream.get("one_flow") \
                        and stream.get("rx_engine") == "dpdk":
                    loss_tip += ("\nAll its packets are one flow, and one core of the receiver gets them all.\n"
                                 "Let the UDP source port count up (Increment), for example 64 ports: then\n"
                                 "all its cores take part.")
            
            # Format interface name with TG ID if available
            if tg_id is not None:
                interface_display = f"TG {tg_id} - {interface}"
            else:
                interface_display = interface
            
            all_streams.append({
                "stream_name": stream_name,
                "interface": interface_display,
                "tx_count": tx_count,
                "rx_count": rx_count,
                "tx_rate": tx_rate,
                "rx_rate": rx_rate,
                "loss_pct": loss_pct,
                "loss_sure": loss_sure,
                "loss_low": loss_low,
                "loss_tip": loss_tip,
                "all_sent": bool(stream.get("all_sent")),
                "status": status,
                "flow_tracking": flow_tracking,
                "not_counted": "" if flow_tracking or raw_rx else self._why_not_counted(
                    stream_id, stream.get("loss_not_measured"), stream.get("engine") == "rdma"),
                "dpdk_enable": bool(stream.get("dpdk_enable", False)),
                "dpdk_tx_cores": int(stream.get("dpdk_tx_cores") or 1),
                "stream_id": stream_id,
                # v0.2.77: runtime engine + fallback markers from the
                # stats endpoint. Set ONLY when the launcher had to swap
                # engines mid-flight (e.g. tx_worker rc=100); absent in
                # the common case.
                "runtime_engine": stream.get("runtime_engine"),
                "runtime_fallback_reason": stream.get("runtime_fallback_reason"),
                "rate_wanted": stream.get("rate_wanted"),
                "held_back": stream.get("held_back"),
                # Why its DPDK sender or receiver doesn't work
                "last_error": stream.get("last_error"),
                # v0.3.12: forward the requested engine + RDMA config so
                # the engine-column renderer (line ~1950) can pick up
                # "RDMA Send"/"RDMA Write"/etc. labels instead of falling
                # through to the default "Scapy" branch for engine=rdma
                # streams.
                "engine": stream.get("engine") or "",
                "rdma": stream.get("rdma") or {},
                # Averages of an RDMA test that has ended
                "rdma_result": stream.get("rdma_result") or {},
                # Latency-related: raw iface (for the per-iface latency
                # join), the enable_timestamps flag (so the cell can show
                # "off" when the stream wasn't sent with --enable-timestamps),
                # and the per-iface latency stats blob the worker stuffed
                # onto this entry.
                "_raw_iface": interface,
                "enable_timestamps": bool(stream.get("enable_timestamps") or stream.get("latency_enabled")),
                "_latency": stream.get("_latency"),
                "latency_why": why_no_latency(stream),
                "latency_port": port_that_measures(stream),
                # v0.5.115: server-side wire-delivery warning. Set
                # by /api/streams/stats when TX is firing but RX
                # is essentially zero on the configured rx_iface.
                # The RX-count cell renderer surfaces this as an
                # amber ⚠ prefix with the summary in the tooltip.
                # Absent in the common case — when RX matches TX
                # the warning is None.
                "wire_delivery_warning": stream.get("wire_delivery_warning"),
                # v0.5.136: frame_size for the TX/RX Bit Rate cells.
                # Pre-fix the render loop fell back to 64 → on srv06
                # a 1000-byte UEC stream firing at 23.77 Mpps showed
                # "12.17 Gbps" (23.77M × 64 × 8) instead of the
                # actual ~190 Gbps. /api/streams/stats already
                # includes frame_size; just forward it.
                "frame_size": stream.get("frame_size", 64),
            })
        
        # Sort by interface, then by stream name
        all_streams.sort(key=lambda x: (x["interface"], x["stream_name"]))
        
        # Populate table
        self.stream_statistics_table.setRowCount(len(all_streams))
        
        for row, stream in enumerate(all_streams):
            # Stream Name
            name_item = QTableWidgetItem(stream["stream_name"])
            name_item.setData(Qt.UserRole, stream["stream_id"])
            self.stream_statistics_table.setItem(row, 0, name_item)
            
            # Interface
            iface_item = QTableWidgetItem(stream["interface"])
            self.stream_statistics_table.setItem(row, 1, iface_item)

            # Engine — show DPDK queue count if multi-queue, else "Scapy".
            # v0.2.77: when the server marks a RUNTIME fallback (the
            # launcher had to swap engines mid-flight, e.g. tx_worker
            # rc=100), render "Scapy ⚠ (was DPDK)" + the reason in the
            # tooltip so the operator doesn't have to grep journalctl
            # to find out why throughput is half of what it should be.
            #
            # v0.3.12: also recognise runtime_engine == "rdma" so per-
            # stream RDMA (Engine: RDMA (perftest)) renders as such
            # instead of falling through to the "Scapy" default branch.
            # Read the requested engine from stream_data.engine (new
            # field) with the legacy dpdk_enable fallback.
            runtime_engine = stream.get("runtime_engine")
            fallback_reason = stream.get("runtime_fallback_reason")
            requested_engine = (stream.get("engine") or "").strip().lower()
            dpdk_requested = (requested_engine == "dpdk"
                              or bool(stream.get("dpdk_enable")))
            rdma_requested = (requested_engine == "rdma"
                              or runtime_engine == "rdma")
            if runtime_engine == "scapy" and dpdk_requested:
                engine_label = "Scapy ⚠ (was DPDK)"
                engine_color = QColor("#b45309")  # Amber — degraded
            elif rdma_requested:
                # v0.3.12: perftest-driven stream. Label with the
                # test variant when known so the operator can tell
                # send_bw vs write_lat at a glance.
                rdma_cfg = stream.get("rdma") or {}
                test = (rdma_cfg.get("test") or "").strip()
                test_short = {
                    "send_bw": "Send",   "write_bw": "Write",   "read_bw": "Read",
                    "send_lat": "SendL", "write_lat": "WriteL", "read_lat": "ReadL",
                }.get(test, "")
                engine_label = f"RDMA {test_short}".strip()
                engine_color = QColor("#7c3aed")  # Purple — distinct from DPDK blue
            elif dpdk_requested:
                tx_cores = int(stream.get("dpdk_tx_cores") or 1)
                if tx_cores > 1:
                    engine_label = f"DPDK ×{tx_cores}"
                else:
                    engine_label = "DPDK"
                engine_color = QColor("#1d4ed8")  # Blue for DPDK
            else:
                engine_label = "Scapy"
                engine_color = QColor("#6b7280")  # Gray
            engine_item = QTableWidgetItem(engine_label)
            engine_item.setTextAlignment(Qt.AlignCenter)
            engine_item.setForeground(engine_color)
            engine_item.setFont(QFont("", 12, QFont.Bold))
            if fallback_reason:
                engine_item.setToolTip(
                    f"Engine: Scapy, not DPDK as asked\n\n"
                    f"Reason: {fallback_reason}\n\n"
                    f"The stream is sent all the same, but slower than "
                    f"with DPDK."
                )
            else:
                engine_item.setToolTip(
                    f"Engine: {'DPDK tx_worker' if dpdk_requested else 'Scapy/kernel'}"
                    + (f"\nTX queues: {stream.get('dpdk_tx_cores', 1)}"
                       if dpdk_requested else "")
                )
            if stream.get("last_error"):
                if "⚠" not in engine_label:
                    engine_item.setText(f"{engine_label} ⚠")
                engine_item.setForeground(QColor("#b45309"))
                engine_item.setToolTip(
                    f"{stream['last_error']}\n\n{engine_item.toolTip()}")
            self.stream_statistics_table.setItem(row, 2, engine_item)

            # TX Count
            # v0.5.374 (audit stream-stats-string-sort): use
            # NumericSortItem so numeric column sort works.
            tx_item = _make_numeric_item(
                format_number(stream["tx_count"]),
                stream["tx_count"],
            )
            self.stream_statistics_table.setItem(row, 3, tx_item)

            # RX Count
            rx_count = stream["rx_count"]
            not_counted = stream["not_counted"]
            if rx_count is None:
                rx_display = "N/A"
            elif not_counted:
                rx_display = "—"        # a 0 would look like a loss
            else:
                rx_display = format_number(rx_count)
            # v0.5.115: prefix ⚠ when the server's switch-cap
            # detector flagged this stream — TX is firing but RX
            # is essentially zero. Tooltip carries the full
            # summary (named causes ordered by what we hit in
            # the srv06 saga). Cell stays in the same column so
            # row layout is unaffected; the indicator is purely
            # informational.
            wdw = None if not_counted else stream.get("wire_delivery_warning")
            if wdw and isinstance(wdw, dict):
                rx_display = f"⚠ {rx_display}"
            # v0.5.374: numeric-aware item; sort by rx_count when
            # it's a real integer, else fall back to text order
            # ("N/A" sinks to bottom, warning-prefixed rows sort
            # by the underlying number not the ⚠ glyph).
            rx_item = _make_numeric_item(
                rx_display,
                rx_count if isinstance(rx_count, (int, float)) else None,
            )
            if not_counted:
                rx_item.setForeground(QColor("#9ca3af"))
                rx_item.setToolTip(not_counted)
            if stream["flow_tracking"] and isinstance(rx_count, int) and stream["tx_count"] > 0 and rx_count == 0:
                rx_item.setForeground(QColor("#ef4444"))  # Red for 100% loss
            if wdw and isinstance(wdw, dict):
                # Amber wins over the red "100% loss" foreground
                # because the warning IS the explanation for the
                # loss — both stem from the same observation but
                # the warning gives the operator something to
                # act on instead of just stating the symptom.
                rx_item.setForeground(QColor("#b45309"))
                summary = wdw.get("summary") or "Wire is dropping frames."
                rx_item.setToolTip(summary if wdw.get("reason") == "card" else
                    f"⚠ Wire delivery warning\n\n{summary}\n\n"
                    f"See Help → DPDK Traffic Blast Workflow → "
                    f"Troubleshooting: RX = 0 with DPDK."
                )
            self.stream_statistics_table.setItem(row, 4, rx_item)

            # TX Rate — bold + blue to match the Interface Statistics tab's
            # Send Frame Rate row, so the live throughput readout looks the
            # same regardless of which tab the user happens to be on.
            # v0.5.415 (audit stats-DD2): restore the Q3 (v0.5.400)
            # None-vs-0.0 distinction. Pre-fix the OR-with-0.0
            # collapsed "server hasn't reported yet" (None) into the
            # same "0.00 pps" green-zero as "genuinely idle" (0.0),
            # defeating exactly the false-positive Q3 was written to
            # fix. Now: None → "—" (muted grey), 0.0 → "0.00 pps".
            tx_rate = stream.get("tx_rate")
            if rdma_requested and not tx_rate:
                tx_rate = None      # perftest tells it when it has ended
            if tx_rate is None:
                tx_rate_display = "—"
            elif tx_rate == 0.0:
                tx_rate_display = "0.00 pps"
            else:
                tx_rate_display = format_rate(tx_rate)
            # v0.5.374: numeric-aware; sort by raw pps.
            tx_rate_item = _make_numeric_item(tx_rate_display, tx_rate or 0.0)
            tx_rate_item.setFont(QFont("Monaco, Consolas, monospace", 12, QFont.Bold))
            if tx_rate is None:
                tx_rate_item.setForeground(QColor("#9ca3af"))  # muted grey — unknown
            else:
                tx_rate_item.setForeground(QColor("#1d4ed8"))  # Blue for TX
            slow = self._why_slower_than_wanted(stream)
            if slow:
                tx_rate_item.setText(f"{tx_rate_display} ⚠")
                tx_rate_item.setForeground(QColor("#b45309"))
                tx_rate_item.setToolTip(slow)
            self.stream_statistics_table.setItem(row, 5, tx_rate_item)

            # RX Rate — same monospace as TX but regular weight + darker
            # neutral, matching the Receive Frame Rate row in Interface Stats.
            # v0.5.415 (audit stats-DD2): same None-vs-0.0 fix as TX.
            rx_rate = None if not_counted else stream.get("rx_rate")
            if rx_rate is None:
                rx_rate_display = "—"
            elif rx_rate == 0.0:
                rx_rate_display = "0.00 pps"
            else:
                rx_rate_display = format_rate(rx_rate)
            # v0.5.374: numeric-aware; sort by raw pps.
            rx_rate_item = _make_numeric_item(rx_rate_display, rx_rate or 0.0)
            if rx_rate is None:
                rx_rate_item.setForeground(QColor("#9ca3af"))  # muted grey — unknown
            else:
                rx_rate_item.setForeground(QColor("#111827"))
            self.stream_statistics_table.setItem(row, 6, rx_rate_item)

            # TX Bit Rate / RX Bit Rate — derived from the per-second rate
            # and the stream's frame_size (rate × bytes × 8). Bit-rate
            # auto-formats to Gbps/Mbps/Kbps the same way the Interface
            # Statistics tab does, so a 100G line-rate stream shows
            # "~395 Gbps" right alongside its "32.79 Mpps".
            try:
                _fs = int(stream.get("frame_size") or 64)
            except (ValueError, TypeError):
                _fs = 64
            rdma_gbps = stream["rdma_result"].get("bw_avg_gbps")
            tx_bps_val = rdma_gbps * 1e9 if rdma_gbps else (tx_rate or 0.0) * _fs * 8
            rx_bps_val = (rx_rate or 0.0) * _fs * 8

            def _format_bps(v):
                if not v or v <= 0:
                    return "0.00 bps"
                if v >= 1_000_000_000:
                    return f"{v / 1_000_000_000:.2f} Gbps"
                if v >= 1_000_000:
                    return f"{v / 1_000_000:.2f} Mbps"
                if v >= 1_000:
                    return f"{v / 1_000:.2f} Kbps"
                return f"{v:.2f} bps"

            # TX Bit Rate — bold + blue (paired with TX Rate at col 5).
            # v0.5.374: numeric-aware; sort by raw bps.
            tx_bps_item = _make_numeric_item(_format_bps(tx_bps_val), tx_bps_val)
            tx_bps_item.setFont(QFont("Monaco, Consolas, monospace", 12, QFont.Bold))
            tx_bps_item.setForeground(QColor("#1d4ed8"))
            if rdma_gbps:
                tx_bps_item.setToolTip("Average of the RDMA test")
            self.stream_statistics_table.setItem(row, 7, tx_bps_item)

            # RX Bit Rate — neutral, matches RX Rate styling.
            # v0.5.374: numeric-aware; sort by raw bps.
            rx_bps_item = _make_numeric_item("—" if not_counted else _format_bps(rx_bps_val), rx_bps_val)
            rx_bps_item.setForeground(QColor("#9ca3af" if not_counted else "#111827"))
            if not_counted:
                rx_rate_item.setToolTip(not_counted)
                rx_bps_item.setToolTip(not_counted)
            self.stream_statistics_table.setItem(row, 8, rx_bps_item)

            # Latency (μs) — sourced from /api/latency/stats per-interface,
            # joined onto the stream by its raw iface name (the polling
            # worker stuffs `_latency` onto each stream entry before this
            # function sees it). The number itself is p50 in microseconds;
            # tooltip carries the full min/avg/p50/p99/max + sample count
            # so a hover tells the whole story without widening the column.
            #
            # Three display states:
            #   - "—"  : sampler not running for this iface (or no samples
            #             yet). Muted gray.
            #   - "X.YY us" : real reading, color-coded by magnitude
            #             (green <100us, amber <1ms, red ≥1ms).
            #   - "off" : stream wasn't sent with --enable-timestamps, or not
            #             with DPDK, and therefore can't have NLAT-tagged
            #             frames. Muted.
            lat = stream.get("_latency") or {}
            ts_enabled = bool(stream.get("enable_timestamps") or stream.get("latency_enabled"))
            p50 = lat.get("p50_us")
            rdma_us = stream["rdma_result"].get("lat_avg_us")
            if rdma_us is not None:
                lat_text = f"{rdma_us:.2f}"
                lat_color = QColor("#10b981")
                lat_tip = "Average of the RDMA test"
            elif not ts_enabled:
                lat_text = "off"
                lat_color = QColor("#9ca3af")
                lat_tip = ("Latency timestamps disabled for this stream.\n"
                           "Re-create the stream with the 'Enable timestamps' "
                           "checkbox set to measure one-way latency.")
            elif not has_timestamps(stream):
                lat_text = "off"
                lat_color = QColor("#9ca3af")
                lat_tip = (f"{'RDMA' if rdma_requested else 'Scapy'} sends this stream. "
                           "Latency is measured only for streams that DPDK sends.")
            elif p50 is None:
                lat_text = "—"
                lat_color = QColor("#9ca3af")
                lat_tip = stream["latency_why"] or lat.get("why_not")
                if lat_tip:
                    pass
                elif str(lat.get("status") or "").startswith("crashed:"):
                    lat_tip = f"The latency can't be measured: {lat['status'][8:].strip()}"
                elif lat.get("samples_impossible_latency"):
                    lat_tip = ("The packets come from another server. Its clock can't be "
                               "compared,\nso the latency is known only for a stream that "
                               "one server sends and receives.")
                else:
                    lat_tip = (f"No packet with a time has come to "
                               f"{stream['latency_port'] or 'the receiving port'} yet.")
            else:
                if p50 < 100:
                    lat_color = QColor("#10b981")
                elif p50 < 1000:
                    lat_color = QColor("#f59e0b")
                else:
                    lat_color = QColor("#ef4444")
                lat_text = f"{p50:.1f}"
                lat_tip = latency_tip(lat)
            lat_item = QTableWidgetItem(lat_text)
            lat_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            lat_item.setFont(QFont("Monaco, Consolas, monospace", 12, QFont.Bold))
            lat_item.setForeground(lat_color)
            lat_item.setToolTip(lat_tip)
            self.stream_statistics_table.setItem(row, 9, lat_item)

            # Loss % — only meaningful when flow tracking is on AND the
            # stream is actively running. A non-flow-tracked stream has no
            # way to know rx_count, so reporting "100% loss" on those
            # (which the previous code did, in red) was misleading. Show
            # a muted "—" instead.
            # v0.3.7: also treat loss_pct=None as "not yet measured" so
            # a running stream in its warmup window (tx_count=0) shows
            # "—" instead of a false-positive "0.00% green" reading.
            loss_pct = stream["loss_pct"]
            stream_running = str(stream.get("status", "")).lower() == "running"
            if not stream["flow_tracking"]:
                loss_text = "—"
                loss_color = QColor("#9ca3af")  # muted gray
            elif not stream_running and stream["tx_count"] == 0:
                loss_text = "—"
                loss_color = QColor("#9ca3af")
            elif loss_pct is None:
                # v0.3.7: tx_count is 0 (warmup) — no basis to compute.
                loss_text = "—"
                loss_color = QColor("#9ca3af")
            else:
                loss_text = f"{loss_pct:.2f}%"
                low = stream["loss_low"]
                if 0 < loss_pct < 0.005:
                    loss_text = "< 0.01%"
                elif low is not None:
                    least = f"{low:.2f}" if low >= 0.005 else "0"
                    if f"{least}%" != loss_text:
                        loss_text = f"{least} – {loss_text}"
                    loss_pct = low
                elif not stream["loss_sure"]:
                    loss_text = f"≤ {loss_text}"
                if not (stream["loss_sure"] or low):
                    loss_color = QColor("#6b7280")  # Gray: may also be none
                elif loss_pct > 50:
                    loss_color = QColor("#ef4444")  # Red for >50% loss
                elif loss_pct > 10:
                    loss_color = QColor("#f59e0b")  # Orange for >10%
                elif loss_pct > 0:
                    loss_color = QColor("#fbbf24")  # Yellow for >0%
                else:
                    loss_color = QColor("#10b981")  # Green for 0% loss
            loss_item = _make_numeric_item(
                loss_text, None if loss_text == "—" else stream["loss_pct"])
            loss_item.setFont(QFont("", 12, QFont.Bold))
            loss_item.setForeground(loss_color)
            if stream["flow_tracking"]:
                loss_item.setToolTip(stream["loss_tip"])

            self.stream_statistics_table.setItem(row, 10, loss_item)

            # Status
            # v0.5.415 (audit stats-DD1): consult the client-stop
            # pin here too, otherwise this table lies about state
            # for up to the AA1 grace window. Pre-fix, the main
            # streams-config table (server_section.py) correctly
            # forced red via W1/W4/Y1/Z1 pin gates, but this table
            # rendered `stream["status"]` straight from the raw API
            # payload — the pin only mutates `self.streams[...]`
            # (the config dict), never the API payload dict. Result:
            # two tables disagreed for up to 15 s (or indefinitely
            # after v0.5.410 AA1) after every Stop click.
            _sid_status = stream.get("stream_id")
            _pinned_status = getattr(self, "_client_stopped_streams", None) or {}
            if _sid_status and _sid_status in _pinned_status:
                status = "stopped"
            else:
                status = stream.get("status", "unknown")
            # Some cards need seconds to close after the last packet.
            finishing = status.lower() == "running" and stream.get("all_sent", False)
            status_item = QTableWidgetItem("Finishing" if finishing else status.capitalize())
            if status.lower() == "running":
                status_item.setForeground(QColor("#10b981"))  # Green
            elif status.lower() == "stopped":
                status_item.setForeground(QColor("#6b7280"))  # Gray
            else:
                status_item.setForeground(QColor("#ef4444"))  # Red
            status_item.setFont(QFont("", 12, QFont.Bold))
            status_item.setToolTip(stream.get("last_error") or (
                "All packets are sent. The last ones are counted, and the card is "
                "given back." if finishing else ""))
            self.stream_statistics_table.setItem(row, 11, status_item)

            # Flow Tracking
            flow_tracking_item = QTableWidgetItem("Yes" if stream["flow_tracking"] else "No")
            flow_tracking_item.setTextAlignment(Qt.AlignCenter)
            self.stream_statistics_table.setItem(row, 12, flow_tracking_item)

        # v0.5.415 (audit stats-DD4): resizeColumnsToContents used
        # to run every 2 s poll — snapping back any manual column
        # widening the operator did to read long stream names, and
        # causing visible width jitter as content lengths shifted.
        # Now: run once on the FIRST populated rebuild (when the
        # operator hasn't yet had a chance to size a column), then
        # never again unless the column count itself changes. To
        # re-size explicitly, right-click the header and pick
        # "Resize Columns to Contents" (Qt built-in).
        try:
            _prev_col_count = getattr(self, "_stream_stats_last_col_count", -1)
            _now_col_count = self.stream_statistics_table.columnCount()
            _autosized = getattr(self, "_stream_stats_autosized", False)
            if not _autosized or _now_col_count != _prev_col_count:
                # Loss % is a dash at first. Its longest text comes later.
                _loss_item = self.stream_statistics_table.item(0, 10)
                _loss_text = _loss_item.text()
                _loss_item.setText("10.00 – 100.00%")
                self._stream_stats_sizing = True
                self.stream_statistics_table.resizeColumnsToContents()
                self._stream_stats_sizing = False
                _loss_item.setText(_loss_text)
                self._stream_stats_autosized = True
                self._stream_stats_last_col_count = _now_col_count
            self._widen_stream_stats_columns()
        except Exception:
            pass
        finally:
            self._stream_stats_sizing = False

        # v0.2.99: restore sort indicator + re-apply filter + update
        # the last-refresh chip. The capture happened at the top of
        # this method; restore here so the operator's chosen sort
        # column persists across the 2 s rebuild.
        try:
            self.stream_statistics_table.setSortingEnabled(_was_sorting)
            restore_sort_state(self.stream_statistics_table, _sort_state)
        except (NameError, Exception):
            # _sort_state / _was_sorting weren't set (early-return
            # path above). Nothing to restore.
            pass
        try:
            self._apply_stream_filter()
        except Exception:
            pass
        try:
            self._update_last_refresh_chip()
        except Exception:
            pass

    # ─────────────────────────────────────── v0.2.99 helpers
    @staticmethod
    def _filter_line(what, tip, changed):
        """(line, its field): "Filter:" and a field, to go above a table."""
        line, label, field = QHBoxLayout(), QLabel("Filter:"), QLineEdit()
        line.setContentsMargins(0, 0, 0, 2)
        line.setSpacing(6)
        label.setStyleSheet("color: #6b7280; font-size: 11px;")
        field.setPlaceholderText(what)
        field.setClearButtonEnabled(True)
        field.setFixedHeight(22)
        field.setMaximumWidth(280)
        field.setStyleSheet(
            "QLineEdit { border: 1px solid #cbd5e1; border-radius: 4px;"
            "  padding: 0 6px; font-size: 12px; background: #ffffff; }"
            "QLineEdit:focus { border-color: #2563eb; }")
        field.setToolTip(tip)
        field.textChanged.connect(changed)
        line.addWidget(label)
        line.addWidget(field)
        line.addStretch(1)
        return line, field

    def _show_the_ports_wanted(self, _text=None):
        """Hide the columns of Interface Statistics that the filter leaves out."""
        table, wanted = self.statistics_table, self.port_filter_edit.text().strip().lower()
        for col in range(table.columnCount()):
            name = table.horizontalHeaderItem(col)
            table.setColumnHidden(col, name is not None and wanted not in name.text().lower())

    def _on_stream_filter_changed(self, text):
        """Cache the needle and re-hide rows. Lower-cased here so the
        per-row walk in `_apply_stream_filter` doesn't have to do it
        N times per refresh."""
        self._stream_filter_needle = (text or "").strip().lower()
        self._apply_stream_filter()

    def _apply_stream_filter(self):
        """Walk the stream-statistics table and hide rows that don't
        contain the cached needle in any of: Stream Name (col 0),
        Interface (col 1), Engine (col 2). Empty needle = show all."""
        if not hasattr(self, "stream_statistics_table") \
                or self.stream_statistics_table is None:
            return
        needle = getattr(self, "_stream_filter_needle", "")
        table = self.stream_statistics_table
        for row in range(table.rowCount()):
            if not needle:
                table.setRowHidden(row, False)
                continue
            match = False
            for col in (0, 1, 2):
                item = table.item(row, col)
                if item is not None and needle in item.text().lower():
                    match = True
                    break
            table.setRowHidden(row, not match)

    def _on_refresh_pause_toggled(self, checked):
        """Pause button flip. The two update_* paths check
        `self._refresh_paused` at entry and bail early when True.
        Button label flips so the operator can see at a glance whether
        the GUI is live or frozen."""
        self._refresh_paused = bool(checked)
        try:
            self.pause_refresh_button.setText("Resume" if checked else "Pause")
        except Exception:
            pass
        # When resuming, force-fire an immediate refresh of the chip so
        # the operator sees a fresh timestamp instead of the stale one
        # the dock froze on.
        if not checked:
            try:
                self._update_last_refresh_chip()
            except Exception:
                pass

    def _update_last_refresh_chip(self):
        """Stamp the action-bar chip with the current wall-clock time.
        Called at the end of every successful (non-paused) rebuild of
        the stream table — that's the operator's primary "is this
        fresh?" signal. Format: ``Updated HH:MM:SS``.

        v0.5.415 (audit stats-DD7): also stamps a monotonic
        timestamp so the watchdog (`_check_refresh_chip_staleness`)
        can flip the chip amber when polling wedges."""
        if not hasattr(self, "last_refresh_label") \
                or self.last_refresh_label is None:
            return
        now = _time.localtime()
        ts = f"{now.tm_hour:02d}:{now.tm_min:02d}:{now.tm_sec:02d}"
        try:
            self.last_refresh_label.setText(f"Updated {ts}")
            # Reset to neutral grey — the watchdog below will flip
            # to amber if no fresh update arrives within
            # _REFRESH_STALE_S seconds.
            self.last_refresh_label.setStyleSheet(
                "QLabel { color: #6b7280; font-size: 10px; padding: 0 6px; }"
            )
            self._last_refresh_monotonic = _time.monotonic()
        except Exception:
            pass
        # Lazily arm the staleness watchdog on first stamp. The
        # timer fires every 2 s and flips the chip amber when
        # `now - _last_refresh_monotonic > _REFRESH_STALE_S`.
        try:
            if not getattr(self, "_refresh_stale_timer", None):
                from PyQt5.QtCore import QTimer as _QTimer_dd7
                self._refresh_stale_timer = _QTimer_dd7(self)
                self._refresh_stale_timer.setInterval(2000)
                self._refresh_stale_timer.timeout.connect(
                    self._check_refresh_chip_staleness
                )
                self._refresh_stale_timer.start()
        except Exception:
            pass

    def _check_refresh_chip_staleness(self):
        """v0.5.415 (audit stats-DD7): the watchdog the tooltip
        promised since forever. Runs every 2 s. If the last
        successful stats-table rebuild happened more than
        _REFRESH_STALE_S ago (default 5 s), flip the chip text to
        amber so the operator sees at a glance that polling has
        wedged. When Pause is active we skip the check — the chip
        is intentionally frozen; painting it amber would be
        misleading."""
        _REFRESH_STALE_S = 5.0
        if getattr(self, "_refresh_paused", False):
            return
        if not hasattr(self, "last_refresh_label") \
                or self.last_refresh_label is None:
            return
        _last = getattr(self, "_last_refresh_monotonic", None)
        if _last is None:
            return
        try:
            _age = _time.monotonic() - _last
            if _age > _REFRESH_STALE_S:
                self.last_refresh_label.setStyleSheet(
                    "QLabel { color: #b45309; font-size: 10px; "
                    "padding: 0 6px; font-weight: 600; }"
                )
            else:
                # Only reset to grey if we're currently amber — no
                # need to churn the stylesheet on every tick.
                _ss = self.last_refresh_label.styleSheet() or ""
                if "#b45309" in _ss:
                    self.last_refresh_label.setStyleSheet(
                        "QLabel { color: #6b7280; font-size: 10px; padding: 0 6px; }"
                    )
        except Exception:
            pass

    def export_statistics_csv(self):
        """Dump the visible Interface + Stream statistics tables to a
        CSV file the operator picks via a save dialog.

        Layout: a small header block (timestamp + per-server addresses)
        followed by two sections, each preceded by a ``# Section: ...``
        comment row and that table's header row. Empty tables write the
        header + a ``# (no rows)`` comment instead of being skipped, so
        the file structure is self-describing even mid-test before any
        traffic has flowed.

        This captures the snapshot currently on screen — it does NOT
        re-poll the servers. For a fresh baseline, click Clear Stats
        first, wait one poll, then export.
        """
        from PyQt5.QtWidgets import QFileDialog, QMessageBox
        import csv
        import datetime as _dt
        import os as _os

        default_name = (
            "netgen-stats-"
            + _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            + ".csv"
        )
        default_dir = _os.path.expanduser("~/Downloads")
        default_path = _os.path.join(default_dir, default_name)
        path, _ = QFileDialog.getSaveFileName(
            self, "Export Statistics", default_path, "CSV Files (*.csv)"
        )
        if not path:
            return   # user cancelled

        try:
            with open(path, "w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                # Header block
                w.writerow([f"# netgen statistics export"])
                w.writerow([f"# exported_at: {_dt.datetime.now().isoformat(timespec='seconds')}"])
                servers = getattr(self, "server_interfaces", []) or []
                for s in servers:
                    w.writerow([
                        f"# server: TG {s.get('tg_id','?')} "
                        f"{s.get('address','?')} "
                        f"online={s.get('online', True)}"
                    ])
                w.writerow([])
                # Section 1 — Interface Statistics
                self._dump_table_to_csv(w, "Interface Statistics",
                                       getattr(self, "statistics_table", None))
                w.writerow([])
                # Section 2 — Stream Statistics
                self._dump_table_to_csv(w, "Stream Statistics",
                                       getattr(self, "stream_statistics_table", None))
        except Exception as exc:
            QMessageBox.critical(
                self, "Export Failed",
                f"Could not write CSV to:\n{path}\n\n{type(exc).__name__}: {exc}"
            )
            logger.error(f"[EXPORT] CSV export failed: {exc}")
            return

        QMessageBox.information(
            self, "Export Complete", f"Statistics written to:\n{path}"
        )
        logger.info(f"[EXPORT] Wrote statistics CSV: {path}")

    @staticmethod
    def _dump_table_to_csv(writer, section_name, table):
        """Helper: serialize a QTableWidget to the given csv.writer.

        Writes a section comment, the header row, then each visible (not
        hidden) row as plain cell text, without the hidden columns. Cell widgets that aren't items
        (combos, checkboxes) are read via their `currentText()` or
        `isChecked()` if available; otherwise the cell renders as empty.
        """
        writer.writerow([f"# Section: {section_name}"])
        if table is None or table.columnCount() == 0:
            writer.writerow([f"# (table not available)"])
            return
        headers = []
        columns = [c for c in range(table.columnCount()) if not table.isColumnHidden(c)]
        for c in columns:
            hi = table.horizontalHeaderItem(c)
            headers.append(hi.text() if hi else f"col{c}")
        # Interface Statistics has its names at the side: "Sent Frames", ...
        named = table.verticalHeaderItem(0) is not None
        writer.writerow(([""] if named else []) + headers)
        n_rows = table.rowCount()
        if n_rows == 0:
            writer.writerow([f"# (no rows)"])
            return
        for r in range(n_rows):
            if table.isRowHidden(r):
                continue
            row = []
            if named:
                side = table.verticalHeaderItem(r)
                row.append(side.text() if side else "")
            for c in columns:
                item = table.item(r, c)
                if item is not None:
                    row.append(item.text())
                    continue
                # Cell widget fallback — best-effort for combos / checkboxes.
                w_ = table.cellWidget(r, c)
                if w_ is None:
                    row.append("")
                    continue
                if hasattr(w_, "currentText"):
                    row.append(w_.currentText())
                elif hasattr(w_, "isChecked"):
                    row.append("yes" if w_.isChecked() else "no")
                else:
                    row.append("")
            writer.writerow(row)

    def clear_cached_statistics(self):
        """'Clear Stats' implemented as a baseline tare.

        The server reports kernel netdev counters (tx_packets, rx_packets,
        bytes, errors) which are cumulative since interface up — they can't
        be reset from userspace without ifconfig down/up. Same goes for
        tracker-driven stream tx_count / rx_count: the hot path increments
        them, no API to zero them out.

        Instead, snapshot the current cumulative values and remember them as
        baselines. update_statistics_table / update_stream_statistics_table
        subtract these baselines on each refresh so the display *appears* to
        reset to 0 and counts up from there. Stream/interface rates (fps,
        bps) are instantaneous, not cumulative — no baseline needed.
        """
        logger.info("[INFO] Clearing displayed traffic statistics (taring baselines).")

        # Per-interface baselines for cumulative columns (Sent Frames,
        # Received Frames, Sent Bytes, Received Bytes, Errors). Source the
        # raw cumulative values from _last_statistics — that's what
        # update_statistics_table sees on the next poll, so subtracting
        # this snapshot will correctly reset deltas to 0.
        self._iface_baselines = {}
        # Also of the servers that are not shown now: "_last_statistics" has
        # what was shown last, which is older for these.
        last = {**(getattr(self, "_last_statistics", None) or {}),
                **(getattr(self, "_all_statistics", None) or {})}
        # An older server leaves a stream out when it has ended, and lists it
        # later with its last counts. These are from before the click.
        for run in (getattr(self, "_stream_runs", None) or {}).values():
            if not run.get("listed"):
                run["counts"] = None
        for iface_name, stats in last.items():
            if not isinstance(stats, dict):
                continue
            self._iface_baselines[iface_name] = {
                "tx": int(stats.get("tx", 0) or 0),
                "rx": int(stats.get("rx", 0) or 0),
                "sent_bytes": int(stats.get("sent_bytes", 0) or 0),
                "received_bytes": int(stats.get("received_bytes", 0) or 0),
                "errors": int(stats.get("errors", 0) or 0),
                # v0.5.172: also baseline the PHY counters that
                # drive the Packets Lost / Loss % columns. Pre-fix,
                # `compute_iface_pair_loss` was reading the RAW
                # cumulative-since-boot phy_tx/phy_rx from each
                # poll's stats dict, so the Lost cell kept showing
                # trillions of packets after Clear Stats. Loss %
                # then computed (24M / 1T) * 100 ≈ 0.00% — operator-
                # reported inconsistency on srv06.
                "phy_tx": int(stats.get("phy_tx", 0) or 0),
                "phy_rx": int(stats.get("phy_rx", 0) or 0),
                "look": getattr(self, "_stats_look", 0), "midway": True,
            }

        # Per-stream baselines for the Stream Statistics tab.
        former = getattr(self, "_stream_baselines", None) or {}
        losses = getattr(self, "_latched_loss_pct", None) or {}
        self._stream_baselines = {}
        self._latched_loss_pct = {}
        last_stream = getattr(self, "_last_stream_stats", None) or {}
        for sid, s in last_stream.items():
            tx = int(s.get("tx_count", 0) or 0)
            rx = int(s.get("rx_count", 0) or 0)
            lost, on_way, ahead = tx - rx, 0, 0
            numbers = came = missing = None
            if str(s.get("status") or "running").lower() == "running":
                loss = losses.get(sid) or StreamLoss()
                rate = max(s.get("tx_rate") or 0, loss.rate)
                usual = int(loss.on_way(s, rate))
                sent, missing = loss.numbers(s) or (None, None if rx else 0)
                came = rx if sent is None else sent - missing
                # Those that were sent after the last one that came are lost or
                # on their way: StreamLoss.settle() will know. Until then they
                # are lost when they are too many to be on their way.
                if "seq_expected" in s and (loss.silent or (
                        sent is not None and tx - sent > usual)):
                    lost = max(missing or 0, tx - came)
                    numbers = came + lost, lost
                elif sent is not None:
                    lost, numbers = missing, (sent, missing)
                else:
                    # Only a part of the missing packets is lost for sure.
                    on_way = min(max(0, lost), usual)
                    ahead = loss.ahead_at_click(s, rate)
                    lost = former.get(sid, {}).get("lost", 0) + int(loss.least)
                    numbers = False
            self._stream_baselines[sid] = {
                # What the table takes off. All that was sent before the click
                # and is not lost belongs to before, also when it comes later.
                "tx_count": tx, "rx_count": tx - lost if numbers else rx,
                "sent": tx, "received": rx,
                "on_way": on_way, "lost": lost, "ahead": ahead, "numbers": numbers,
                "came": came, "missing": missing,
                "at_once": StreamLoss.at_once(s) or False,
                "run": s.get("started_at"),
                "_asked_at": s.get("_asked_at", 0),
            }

        # Visual immediate reset — overwrite each numeric cell with its
        # zero-display placeholder so the user sees the click took effect
        # right away, before the next poll repopulates with tared values.
        self.clear_statistics_table()
    def clear_statistics_table(self):
        """Visually zero every numeric cell in both stats tables.

        Previously this called setColumnCount(0) which destroyed the
        per-interface columns until the next poll rebuilt them — looked
        like "Clear Stats half-worked, rates still showing." Now we keep
        structure intact and overwrite each numeric cell with its
        zero-display string. The next polling tick (~1s later) re-fills
        with the now-tared values.

        Status cells, interface labels, and stream names are preserved —
        they're metadata, not stats.
        """
        # ---- Interface Statistics tab ----
        # Row layout: 0 Status (preserve), 1 Sent Frames, 2 Received Frames,
        # 3 Sent Bytes, 4 Received Bytes, 5 Send Frame Rate, 6 Receive Frame
        # Rate, 7 Send Bit Rate, 8 Receive Bit Rate, 9 Errors.
        zero_for_row = {
            1: "0", 2: "0",            # frame counts
            3: "0 B", 4: "0 B",        # byte counts
            5: "0.00 fps", 6: "0.00 fps",
            7: "0.00 bps", 8: "0.00 bps",
            9: "0",                    # errors
        }
        try:
            rows = self.statistics_table.rowCount()
            cols = self.statistics_table.columnCount()
            for r in range(rows):
                if r == 0:  # Status row — keep "up"/"down" intact
                    continue
                placeholder = zero_for_row.get(r)
                if placeholder is None:
                    continue
                for c in range(cols):
                    item = self.statistics_table.item(r, c)
                    if item is None:
                        item = QTableWidgetItem(placeholder)
                        item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                        self.statistics_table.setItem(r, c, item)
                    else:
                        item.setText(placeholder)
                        # Drop any prior color (red errors, etc.)
                        item.setForeground(QColor("#1f2937"))
        except Exception as e:
            logger.debug(f"[CLEAR STATS] interface table reset failed: {e}")

        # ---- Stream Statistics tab ----
        # Column layout: 0 Stream Name, 1 Interface, 2 Engine, 3 TX Count,
        # 4 RX Count, 5 TX Rate, 6 RX Rate, 7 TX Bit Rate, 8 RX Bit Rate,
        # 9 Latency (μs), 10 Loss %, 11 Status, 12 Flow Tracking.
        if hasattr(self, "stream_statistics_table") and self.stream_statistics_table is not None:
            zero_for_col = {
                3: "0", 4: "0",                          # counts
                5: "0.00 pps", 6: "0.00 pps",            # rates (pps)
                7: "0.00 bps", 8: "0.00 bps",            # rates (bps)
                9: "—",                                  # latency
                10: "—",                                 # loss
            }
            try:
                rows = self.stream_statistics_table.rowCount()
                cols = self.stream_statistics_table.columnCount()
                for r in range(rows):
                    for c in range(cols):
                        placeholder = zero_for_col.get(c)
                        if placeholder is None:
                            continue
                        item = self.stream_statistics_table.item(r, c)
                        if item is None:
                            item = QTableWidgetItem(placeholder)
                            item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                            self.stream_statistics_table.setItem(r, c, item)
                        else:
                            item.setText(placeholder)
                            if c in (9, 10):
                                item.setForeground(QColor("#9ca3af"))
            except Exception as e:
                logger.debug(f"[CLEAR STATS] stream table reset failed: {e}")
        
        #print("Traffic statistics cleared.")
    def enable_make_server_online_menu(self):
        """Enable the 'Make Server Online' menu item to allow user-initiated retry."""
        if hasattr(self, 'make_server_online_action'):
            self.make_server_online_action.setEnabled(True)