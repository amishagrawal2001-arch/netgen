"""'Blast a Flow' dialog — v0.3.11 Phase 3.

Composition of:
  1. The orchestrator dialog (Phase 2) that makes DPDK ready.
  2. A sample-stream POST that fires a 1500-byte UDP flow at line
     rate on the freshly-bound NIC the instant binding succeeds.

End-state: from operator click to packets flying is ONE click +
one NIC pick.

The sample stream is ephemeral — it lives on the server side
(POST /api/traffic/start) but doesn't enter the client's local
``self.streams`` dict. That means it won't appear in the Streams
tab; this is deliberate for the v1 'smoke test / demo button'
shape. The in-dialog Stop button ends it, closing the dialog or the
client does, and so does Stop All. The dialog says so in the
post-start summary so the operator knows what they're looking at.

Future direction (v0.3.12+): wire the started stream into the
local streams dict so it shows up in the Streams tab and stays
controllable from there.
"""

from __future__ import annotations

import html
import ipaddress
import logging
import re
import time
import uuid
from typing import Optional

from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QFontDatabase, QPalette
from PyQt5.QtWidgets import (
    QFrame, QGridLayout, QGroupBox, QLabel, QLineEdit, QMessageBox, QSpinBox,
)

from utils.dpdk_orchestrator import (
    answer_error, card_needs_vfio, is_management_card,
)
from utils.qthread_keepalive import keep
from widgets.dpdk_cards import ask, color, colored, host_of
from widgets.dpdk_make_ready_dialog import MakeDpdkReadyDialog
from widgets.scroll_body import scroll_body


logger = logging.getLogger(__name__)


def _api_worker():
    """Late import — same lazy pattern as the orchestrator dialog
    to avoid circular imports."""
    from traffic_client.dpdk_menu_actions import _DpdkApiWorker
    return _DpdkApiWorker


# ─────────────────────────────────── defaults

# v0.3.11 line-rate tuning: defaults chosen so a one-click blast
# on a freshly-bound NIC ACTUALLY HITS the wire's line rate, not
# just "blasts packets." See _LINE_RATE_RATIONALE block below.
DEFAULT_FRAME_SIZE = 1500         # Ethernet MTU — see rationale
DEFAULT_SRC_IP = "10.0.0.1"
DEFAULT_DST_IP = "10.0.0.2"
DEFAULT_DST_UDP_PORT = 9999
DEFAULT_RATE_PPS = 0              # 0 = line rate (no DPDK cap)

# v0.3.11 bug fix: tx_worker requires src_mac, dst_mac, src_ip,
# dst_ip — if any are missing it logs "missing required fields"
# (utils/dpdk_tx_worker.py:230) and exits with code 2. The launch
# path doesn't surface the exit code, so the stream registers in
# stream_tracker (engine reports "DPDK") but tx_count stays at 0.
# User reported: "Blast a Flow shows blasting but 0 packets".
#
# Line-rate-tuned defaults:
#   * src_mac — locally-administered unicast (02:xx prefix; no
#     vendor-OUI collision).
#   * dst_mac — locally-administered UNICAST (02:00:00:00:00:02).
#     Was broadcast ff:ff:ff:ff:ff:ff for "no ARP needed"; switched
#     to unicast because broadcast frames trigger special handling
#     on many drivers (software filter, rate cap) and rarely hit
#     actual wire line rate. Unicast frames go straight through
#     the NIC's TX path at full speed. No ARP needed either way —
#     the sender hard-codes the dst MAC.
DEFAULT_SRC_MAC = "02:00:00:00:00:01"
DEFAULT_DST_MAC = "02:00:00:00:00:02"

# ───── _LINE_RATE_RATIONALE ─────
# Why DEFAULT_FRAME_SIZE = 1500 (changed from 64):
#
#   Frame  |  pps for 100G  | Single-core tx_worker | Hits 100G?
#   -------+----------------+-----------------------+------------
#     64 B |    148.8 Mpps  |     ~46 Mpps          |  NO (~23 G)
#    128 B |     84.4 Mpps  |     ~46 Mpps          |  NO (~47 G)
#    512 B |     23.5 Mpps  |     ~46 Mpps          | barely
#   1500 B |      8.2 Mpps  |     ~46 Mpps          |  YES (line)
#   9000 B |      1.4 Mpps  |     ~46 Mpps          |  YES (trivial)
#
# 64 B is the IETF RFC 2544 stress test (max pps) — useful when
# you specifically want to find out where the NIC tops out, but
# it's the WORST default for a one-click "did line rate work?"
# demo. The user's earlier blast showed 23 Gbps on a 100G NIC at
# 64 B (single-core tx_worker capped at ~46 Mpps); switching to
# 1500 B requires only 8.2 Mpps for full 100 Gbps line rate,
# which a single tx_worker thread hits comfortably. Operators
# who want the 64 B stress test override in the Sample Stream
# group — the frame size field accepts 60..9216.
# ────────────────────────────────


def _build_sample_stream(
    iface_key: str,
    *,
    frame_size: int = DEFAULT_FRAME_SIZE,
    src_ip: str = DEFAULT_SRC_IP,
    dst_ip: str = DEFAULT_DST_IP,
    dst_port: int = DEFAULT_DST_UDP_PORT,
    rate_pps: int = DEFAULT_RATE_PPS,
    src_mac: str = DEFAULT_SRC_MAC,
    dst_mac: str = DEFAULT_DST_MAC,
    tx_cores: int = 0,
) -> dict:
    """Build the minimal stream dict that /api/traffic/start accepts.

    v0.3.11: top-level ``mac_source_address`` / ``mac_destination_
    address`` / ``src_ip`` / ``dst_ip`` are CRITICAL — tx_worker's
    ``_resolve_l2_l3_l4`` (utils/dpdk_tx_worker.py:925) reads from
    top-level OR ``protocol_data.{mac,ipv4,udp}``. It does NOT
    read ``protocol_selection`` (that's a GUI-only key). Pre-fix,
    this builder only populated protocol_selection — tx_worker saw
    all four required fields as missing and exited with code 2
    immediately after launch. Stream tracker still reported it as
    Running, so the dialog thought everything was fine.
    """
    stream_id = str(uuid.uuid4())
    # The server ends a stream of the same name on the same card.
    name = f"blast-flow-{iface_key.split()[-1]}-{stream_id[:6]}"
    stream = {
        "name": name,
        "stream_name": name,
        "stream_id": stream_id,
        "enabled": True,
        "status": "stopped",
        "engine": "dpdk",
        "rx_port": iface_key,  # loopback rx on same iface
        # ── tx_worker-readable fields (top level) ──
        # See _resolve_l2_l3_l4 in utils/dpdk_tx_worker.py:925.
        "mac_source_address": src_mac,
        "mac_destination_address": dst_mac,
        "src_ip": src_ip,
        "dst_ip": dst_ip,
        "udp_source_port": 1234,
        "udp_destination_port": dst_port,
        "vlan_id": None,
        "frame_size": frame_size,
        "stream_rate_type": ("Packets Per Second (PPS)" if rate_pps
                             else "Line Rate"),
        "stream_pps_rate": rate_pps,
        # protocol_selection — GUI cosmetic shape (stream-stats
        # display reads it). Keep in sync with top-level so what
        # the operator sees matches what tx_worker actually sends.
        "protocol_selection": {
            "name": name,
            "enabled": True,
            "frame_type": "fixed",
            "fixed_size": frame_size,
            "L1": "Ethernet",
            "L2": "Ethernet",
            "L3": "IPv4",
            "L4": "UDP",
            "src_mac": src_mac,
            "dst_mac": dst_mac,
            "src_ip": src_ip,
            "dst_ip": dst_ip,
            "dst_port": dst_port,
            "rate_pps": rate_pps,  # 0 = line rate
            "dpdk_enable": True,
        },
    }
    if tx_cores:        # else the server chooses
        stream["dpdk_tx_cores"] = tx_cores
    return stream


def _stop_request(flow: dict) -> dict:
    """/api/traffic/stop takes a list of entries, not a dict by interface as
    /api/traffic/start does: with that it answers 200 and stops nothing."""
    return {"streams": [{key: flow[key] for key in
                         ("interface", "stream_id", "stream_name")}]}


def stop_flow(flow: dict, then=None, starting=None) -> None:
    """Stop a flow whose window is closed. When that does not work it is
    tried once more. ``then(error)`` is told at the end; "" means that the
    flow does not run any more. ``starting`` is the thread that still starts
    it: a stop that overtakes it would stop nothing."""
    tries = [1, 2]

    def send():
        if starting is not None and starting.isRunning():
            QTimer.singleShot(100, send)
            return
        tries.pop()
        w = _api_worker()(
            method="POST",
            url=f"{flow['server']}/api/traffic/stop",
            json=_stop_request(flow),
            timeout=15,         # the server waits for the last packets
        )
        w.done.connect(answered)
        keep(w)
        w.start()

    def answered(data, err):
        error = answer_error(data, err)
        if error and tries:
            QTimer.singleShot(1000, send)
        elif then is not None:
            then(error)

    send()


def _in_units(value: float, units, digits=1) -> str:
    for unit in units[:-1]:
        if value < 1000:
            break
        value /= 1000
    else:
        unit = units[-1]
    return f"{value:.{digits}f}".rstrip("0").rstrip(".") + f" {unit}"


def _pps(value: float) -> str:
    return _in_units(value, ("pps", "Kpps", "Mpps", "Gpps"), 2)


def _is_ipv4(text: str) -> bool:
    try:
        ipaddress.IPv4Address(text)
        return True
    except ValueError:
        return False


def _is_mac(text: str) -> bool:
    return bool(re.fullmatch(r"([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", text))


# ─────────────────────────────────── dialog


class DpdkBlastFlowDialog(MakeDpdkReadyDialog):
    """Make DPDK ready + start a sample 1500 B UDP line-rate flow.

    Adds three things on top of the parent:
      * Title says "Blast a Flow".
      * After the parent emits ``finished_ready(iface)``, kick a
        POST to /api/traffic/start with a sample stream.
      * Once the stream is running, the dialog stays open showing
        a Stop button and what the server says about the flow.
    """

    flow_changed = pyqtSignal()     # a flow began or ended

    READY_BUTTON = "Choose a card and start…"
    READY_NEXT = ("Click <b>Choose a card and start…</b>: the sample flow "
                  "starts as soon as you have chosen a card.")

    def __init__(self, server_url: str, **kw):
        super().__init__(server_url, **kw)
        self.setWindowTitle("Blast a DPDK Flow")
        # v0.3.11 modality flip: the parent (MakeDpdkReadyDialog)
        # sets ApplicationModal so its short setup flow blocks the
        # rest of the GUI. Blast a Flow REUSES that dialog but
        # also keeps running indefinitely while traffic blasts —
        # the operator legitimately wants to look at stream stats,
        # check the chassis table, or kick off something else in
        # the main window while the flow is in flight. Override
        # to NonModal so the main window stays interactive. The
        # flow continues even if focus moves away; closing the
        # dialog still issues the stop request via closeEvent.
        self.setWindowModality(Qt.NonModal)
        self._active_stream_id: Optional[str] = None
        self._starting = None       # the start request that still runs
        self._active_iface: Optional[str] = None
        self._sent: dict = {}       # the stream as it was sent
        # What the main button does. None: the steps before a flow, which are
        # those of the parent.
        self._then = None
        self._stopping = False
        self._asked_about = set()   # management cards the user agreed to
        # v0.3.11 multi-dialog safety: the menu handler sets this
        # to a callable that returns (server, iface) of the flows
        # of sibling Blast Flow dialogs. We use it in
        # _on_dpdk_ready to warn before starting a second
        # tx_worker on the same NIC (DPDK PMD lock contention or
        # silent throughput halving). Default no-op so direct
        # construction (tests, standalone use) still works.
        self._sibling_iface_provider = lambda: set()
        # v0.3.11: live tx_count / tx_rate poll. The main window's
        # iface stats table reads kernel counters (psutil) — for
        # Mellanox bifurcated NICs, DPDK transmits via RDMA verbs
        # which BYPASS the kernel, so the table stays at 0 even
        # when tx_worker is hammering line rate. Operator then sees
        # "Flow blasting" in the dialog but 0 fps in the table and
        # concludes the flow isn't working. We poll
        # /api/streams/stats here so the dialog itself surfaces
        # the actual per-stream TX from stream_tracker (which
        # tx_worker reports into) — visible regardless of NIC type.
        self._stats_timer: Optional[QTimer] = None
        self._last_tx_count: int = 0
        self._started_at: Optional[float] = None
        self._seen = False          # the server has listed the flow
        self._no_answer = 0         # polls in a row
        self._state = ""            # what the text below says about the flow
        # v0.3.11: tx-stall counter — number of consecutive 2s polls
        # where the stream was in the tracker but tx_count stayed
        # at 0. After 3 ticks (~6s) we warn the operator that
        # tx_worker likely crashed at launch (the MAC-fields bug
        # the same release fixed was the symptom; future field-set
        # regressions will surface the same way).
        self._tx_stall_ticks: int = 0

        # Tweak the header to reflect the additional step.
        # The parent's first widget is the intro QLabel.
        if self.layout().count() > 0:
            first_item = self.layout().itemAt(0)
            first_label = first_item.widget() if first_item else None
            if isinstance(first_label, QLabel):
                first_label.setText(
                    "<b>Blast a DPDK Flow</b><br/>"
                    "One-click smoke test. Makes DPDK ready, then sends "
                    "1500-byte UDP packets at line rate on the card you "
                    "choose. The server uses as many cores as the speed of "
                    "the card needs. The flow runs until you click Stop or "
                    "close this window. It is not in the Streams tab."
                )

        # Pre-bind config group — sample-stream parameters the
        # operator can tune before clicking Run. Defaults are sane;
        # most users won't touch them.
        cfg = QGroupBox("Sample Stream")
        # v0.3.11 layout fix: switched from a stack of QHBoxLayout
        # rows (which let long QLineEdit text bleed visually into
        # the next column's label because we never set field
        # borders) to a 4-column grid. Columns: label | field |
        # label | field. The grid auto-aligns labels right + fields
        # left at consistent column widths, so "Dst IP:" can never
        # overlap "10.0.0.1" again. Also gives every QLineEdit a
        # visible border via inline stylesheet so the widget bounds
        # are obvious even in macOS Sonoma's flat theme.
        cv = QGridLayout(cfg)
        cv.setHorizontalSpacing(8)
        # v0.3.11 layout follow-up #2 — vSpacing bumped 6→10. The
        # previous 6 px got VISUALLY EATEN: QGridLayout sizes rows
        # by QLabel.sizeHint() (~19 px) and ignores QLineEdit's
        # setMinimumHeight(24) for row-height calc. The line edits
        # then OVERFLOWED their cells by 5 px each, leaving only
        # ~1 px between the IP row and the MAC row — the user's
        # screenshot showed two line edits effectively touching,
        # reading as "overlapping fields." Fixed by (a) bumping
        # vSpacing so even with overflow the rows stay readable,
        # and (b) setting an EXPLICIT minimum row height on the
        # line-edit rows below (the real fix — the grid then
        # allocates 24 px per row and the spacing isn't consumed).
        cv.setVerticalSpacing(10)
        # Column stretch: labels stay tight, fields share the
        # remaining width 1:1 so the dialog can resize cleanly.
        cv.setColumnStretch(0, 0)
        cv.setColumnStretch(1, 1)
        cv.setColumnStretch(2, 0)
        cv.setColumnStretch(3, 1)

        # v0.3.11 layout follow-up: DROPPED the custom QLineEdit
        # stylesheet (`border + border-radius + padding`) that the
        # previous fix added — on macOS Sonoma it interacted badly
        # with native rendering, causing the field text to look
        # struck-through with weird horizontal artifacts. Native
        # macOS QLineEdit styling already has a crisp visible
        # border, so the original "no visible borders" complaint
        # from earlier turns out to have been a misread of the
        # cramped-row layout, not a missing border.
        #
        # Min widths stay — without them, post-bind reflow could
        # still shrink fields below readable. Min heights are
        # explicit too so the line edit can never compress its
        # text vertically (which was what caused the strikethrough-
        # looking artifacts in the user's screenshot).
        _LINE_EDIT_MIN_HEIGHT = 24
        _IP_MIN_WIDTH = 130    # fits 'ddd.ddd.ddd.ddd/dd' with padding
        _MAC_MIN_WIDTH = 160   # fits 'ff:ff:ff:ff:ff:ff' with padding

        def _style_lineedit(le: QLineEdit, min_width: int) -> None:
            """Apply the standard sizing — no stylesheet, just
            min-width + fixed height. Native macOS / Qt rendering
            handles the border + selection color correctly.
            The mark of a wrong value goes with the next edit.

            setFixedHeight (not setMinimumHeight) so QGridLayout
            sees an authoritative size for row-height calc.
            setMinimumHeight does NOT update sizeHint, and the
            grid was sizing rows by QLabel.sizeHint (~19 px),
            letting line edits overflow their cells by 5 px each
            and eating the vertical spacing between rows."""
            le.setMinimumWidth(min_width)
            le.setFixedHeight(_LINE_EDIT_MIN_HEIGHT)
            le.textEdited.connect(lambda _text, f=le: self._mark(f, True))

        # Row 0: frame size + dst port
        cv.addWidget(QLabel("Frame size (B):"),  0, 0, Qt.AlignRight | Qt.AlignVCenter)
        self._frame_size = QSpinBox()
        self._frame_size.setMinimum(60)
        self._frame_size.setMaximum(9216)
        self._frame_size.setValue(DEFAULT_FRAME_SIZE)
        self._frame_size.setToolTip(
            "Frame size in bytes (60–9216).\n"
            "• 1500 (default) — Ethernet MTU, sized for actual line "
            "rate.\n"
            "• 64 — RFC 2544 max-pps stress test. Rarely fills a fast "
            "card: use it to find the most packets per second.\n"
            "• 9000 — jumbo; requires matching MTU on the NIC and "
            "peer or the frame gets dropped."
        )
        cv.addWidget(self._frame_size, 0, 1)
        cv.addWidget(QLabel("Dst UDP port:"),   0, 2, Qt.AlignRight | Qt.AlignVCenter)
        self._dst_port = QSpinBox()
        self._dst_port.setMinimum(1)
        self._dst_port.setMaximum(65535)
        self._dst_port.setValue(DEFAULT_DST_UDP_PORT)
        cv.addWidget(self._dst_port, 0, 3)

        # Row 1: src IP + dst IP
        cv.addWidget(QLabel("Src IP:"),  1, 0, Qt.AlignRight | Qt.AlignVCenter)
        self._src_ip = QLineEdit(DEFAULT_SRC_IP)
        _style_lineedit(self._src_ip, _IP_MIN_WIDTH)
        cv.addWidget(self._src_ip, 1, 1)
        cv.addWidget(QLabel("Dst IP:"),  1, 2, Qt.AlignRight | Qt.AlignVCenter)
        self._dst_ip = QLineEdit(DEFAULT_DST_IP)
        _style_lineedit(self._dst_ip, _IP_MIN_WIDTH)
        cv.addWidget(self._dst_ip, 1, 3)

        # Row 2: src MAC + dst MAC. tx_worker REQUIRES src+dst MAC
        # — missing them silently kills the flow at launch. Defaults
        # are locally-administered src + UNICAST dst (was broadcast
        # pre-v0.3.11 line-rate tuning — broadcast frames trigger
        # driver-side special handling and rarely hit line rate).
        # The hard-coded dst MAC means no ARP is needed regardless
        # — override with the peer's MAC for a targeted unicast
        # test where you want the peer to actually receive.
        cv.addWidget(QLabel("Src MAC:"), 2, 0, Qt.AlignRight | Qt.AlignVCenter)
        self._src_mac = QLineEdit(DEFAULT_SRC_MAC)
        _style_lineedit(self._src_mac, _MAC_MIN_WIDTH)
        self._src_mac.setToolTip(
            "Source MAC for transmitted frames. Default is a "
            "locally-administered address (02:xx prefix) — no "
            "vendor-OUI collision."
        )
        cv.addWidget(self._src_mac, 2, 1)
        cv.addWidget(QLabel("Dst MAC:"), 2, 2, Qt.AlignRight | Qt.AlignVCenter)
        self._dst_mac = QLineEdit(DEFAULT_DST_MAC)
        _style_lineedit(self._dst_mac, _MAC_MIN_WIDTH)
        self._dst_mac.setToolTip(
            "Destination MAC. Default is locally-administered "
            "UNICAST (02:00:00:00:00:02) — chosen for max line "
            "rate (broadcast frames trigger driver-side special "
            "handling that often caps wire speed). The sender "
            "hard-codes this MAC so no ARP is needed regardless. "
            "Override with the peer's MAC if you want the peer "
            "to actually receive the frames."
        )
        cv.addWidget(self._dst_mac, 2, 3)

        # CRITICAL: equalize ROW HEIGHTS for line-edit rows.
        # QGridLayout sizes each row by the TALLEST item in it, but
        # in practice with QLineEdit setMinimumHeight(24) and
        # QLabel default sizeHint (~19 px), Qt was taking the
        # label's smaller hint and the line edits OVERFLOWED their
        # cell — eating 5 px of the next row's vertical spacing.
        # Net visual in the user's screenshot: IP and MAC line
        # edits with only ~1 px between them, reading as one tall
        # box (the reported "overlapping fields").
        # Fix in three layers so any one of them is enough:
        #   1. setRowMinimumHeight on the line-edit rows
        #   2. Bump every label in those rows to the same min
        #      height so BOTH column-0 and column-1 widgets agree
        #      on the row height the grid should allocate.
        #   3. vSpacing bumped to 10 (above) for extra breathing
        #      room even if a renderer is slightly off.
        _ROW_MIN = _LINE_EDIT_MIN_HEIGHT + 4   # 28 px
        for _row in (1, 2):
            cv.setRowMinimumHeight(_row, _ROW_MIN)
            for _col in (0, 2):
                _item = cv.itemAtPosition(_row, _col)
                if _item is not None and _item.widget() is not None:
                    _item.widget().setMinimumHeight(_LINE_EDIT_MIN_HEIGHT)

        # Row 3: rate (spans both field columns since it's just one
        # widget; label spans label columns).
        cv.addWidget(QLabel("Rate (pps, 0 = line rate):"),
                     3, 0, 1, 2, Qt.AlignRight | Qt.AlignVCenter)
        self._rate_pps = QSpinBox()
        self._rate_pps.setMinimum(0)
        self._rate_pps.setMaximum(50_000_000)
        self._rate_pps.setSingleStep(100_000)
        self._rate_pps.setValue(DEFAULT_RATE_PPS)
        self._rate_pps.setSpecialValueText("0 (line rate)")
        cv.addWidget(self._rate_pps, 3, 2, 1, 2)

        # Row 4: the cores that send.
        cv.addWidget(QLabel("TX cores (0 = auto):"),
                     4, 0, 1, 2, Qt.AlignRight | Qt.AlignVCenter)
        self._tx_cores = QSpinBox()
        self._tx_cores.setMinimum(0)
        self._tx_cores.setMaximum(64)
        self._tx_cores.setSpecialValueText("auto")
        self._tx_cores.setToolTip(
            "Number of CPU cores that send. Auto is usually right: the "
            "server chooses by the speed of the card and the frame size."
        )
        cv.addWidget(self._tx_cores, 4, 2, 1, 2)

        # Insert the sample-stream group right before the action
        # list (which is at index N-3: list, detail, buttonbox).
        # The parent's layout order is:
        #   0 hdr, 1 server, 2 hugepage row, 3 list, 4 detail, 5 buttons
        # We slot Sample Stream after hugepage row (index 3, pushes
        # the list down).
        self.layout().insertWidget(3, cfg)
        # v0.3.11: live TX stats label — sits just above the buttons.
        # Hidden until the flow starts; populated by the 2 s poll
        # against /api/streams/stats. For Mellanox bifurcated NICs
        # this is the ONLY place the operator sees confirmation that
        # packets are actually flowing (kernel counters miss them).
        self._stats_label = QLabel("")
        fixed = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        fixed.setPixelSize(12)
        self._stats_label.setFont(fixed)
        self._stats_label.setFrameShape(QFrame.StyledPanel)
        self._stats_label.setMargin(6)
        # v0.3.11 layout follow-up: wordWrap so the long stats text
        # ("TX: 46 Mpps · 23.3 Gbps · 2,193,742,528 packets total ·
        # engine: DPDK") doesn't force the dialog wider when it
        # first appears. Wrapping keeps the dialog stable so the
        # Sample Stream grid above never reflows.
        self._stats_label.setWordWrap(True)
        self._stats_label.hide()
        # Insert just before the button box (last item).
        self.layout().insertWidget(self.layout().count() - 1, self._stats_label)
        # All of this is higher than a laptop's screen, and squeezed rows run
        # into each other: the fields and the steps scroll. What happens is
        # told below them, always in view, in a lower pane when room is short.
        self._detail.setMinimumHeight(112)
        scroll_body(self, keep=3)

        # Listen for the parent's success signal — fires after the
        # full ready plan completes with a bound NIC.
        self.finished_ready.connect(self._on_dpdk_ready)

    # ─────────────────────────────── multi-dialog coordination

    def set_sibling_iface_provider(self, provider) -> None:
        """Inject a zero-arg callable that returns (server, iface) of
        each flow of the SIBLING Blast Flow dialogs. The menu
        handler wires this so each dialog can warn before starting
        a second tx_worker on a NIC another dialog already owns.

        Kept as a setter (not a constructor kwarg) so existing
        call sites — tests that construct DpdkBlastFlowDialog
        directly — don't break. Default is a no-op set."""
        self._sibling_iface_provider = provider

    # ─────────────────────────────── the main button and the fields

    def _button(self, text: str, then) -> None:
        self._then = then
        self._run_btn.setText(text)
        self._run_btn.setEnabled(True)

    def _on_run(self) -> None:
        if self._ask_anew:
            super()._on_run()
        elif self._then is not None:
            self._then()
        elif self._fields_ok():
            super()._on_run()

    @staticmethod
    def _mark(field: QLineEdit, ok: bool) -> None:
        palette = QPalette()
        if not ok:
            palette.setColor(QPalette.Text, QColor(color("bad", field)))
        field.setPalette(palette)

    def _fields_ok(self) -> bool:
        """Mark the fields that hold no address, and say so. An empty field
        gets its default, so that it shows what is sent."""
        wrong = []
        for field, name, default, check, kind in (
                (self._src_ip, "Src IP", DEFAULT_SRC_IP, _is_ipv4, "an IPv4"),
                (self._dst_ip, "Dst IP", DEFAULT_DST_IP, _is_ipv4, "an IPv4"),
                (self._src_mac, "Src MAC", DEFAULT_SRC_MAC, _is_mac, "a MAC"),
                (self._dst_mac, "Dst MAC", DEFAULT_DST_MAC, _is_mac, "a MAC"),
        ):
            field.setText(field.text().strip() or default)
            ok = check(field.text())
            self._mark(field, ok)
            if not ok:
                wrong.append((field, f"{name}: “{html.escape(field.text())}” "
                                     f"is not {kind} address."))
        if wrong:
            wrong[0][0].setFocus()
            wrong[0][0].selectAll()
            self._detail.setText(colored(
                "bad", "<b>Nothing was started.</b><br>"
                       + "<br>".join(text for _field, text in wrong), self))
        return not wrong

    # ─────────────────────────────── flow start

    def running_flow(self) -> Optional[dict]:
        """The flow that starts or runs now, as far as this window knows."""
        if not self._active_stream_id or not self._active_iface:
            return None
        return {"server": self._server_url, "interface": self._active_iface,
                "stream_id": self._active_stream_id,
                "stream_name": self._sent.get("stream_name") or "blast-flow"}

    def _forget_flow(self) -> None:
        """No flow of this window runs any more."""
        self._stop_stats_poll()
        self._active_stream_id = None
        self._stopping = False
        self._then = None
        self.flow_changed.emit()

    def _offer_again(self, text: str) -> None:
        # Also after a reboot, which ends the flow.
        self._forget_flow()
        self._stats_label.hide()
        super()._offer_again(text)

    def _may_use(self, iface: str) -> bool:
        """Ask before a flow that can do harm on this card."""
        name = html.escape(iface)
        if (iface not in self._asked_about
                and is_management_card(self._used_card or {},
                                       self._mgmt_iface)):
            if not ask(self, "This is the management card",
                       f"<b>{name} keeps the server reachable. Send on it "
                       f"anyway?</b>",
                       "A flow at line rate can cut you and everybody else "
                       "off from the server. Choose another card if you can.",
                       "Send Anyway"):
                return False
            self._asked_about.add(iface)
        # Two tx_worker processes on the same NIC port hit DPDK PMD lock
        # contention OR silently halve throughput as they share the TX
        # queue bandwidth.
        try:
            claimed = set(self._sibling_iface_provider() or ())
        except Exception:
            claimed = set()
        if (self._server_url, iface) in claimed:
            return ask(
                self, "Interface already in use",
                f"<b>{name}</b> is already being blasted by another "
                f"Blast a Flow window.",
                "A second flow on the same card shares its speed, or does "
                "not start at all. Better choose another card.",
                "Start Anyway")
        return True

    def _on_dpdk_ready(self, iface: str) -> None:
        """Called when the parent dialog finishes the ready plan
        with a successful bind. Kick the sample-stream POST."""
        if not self._fields_ok():
            self._active_iface = iface
            self._button("Start Flow", self._on_restart_flow)
            return
        if not self._may_use(iface):
            text = f"<b>Nothing was started on {html.escape(iface)}.</b>"
            self._then = None
            if self._rows:
                self._no_card(self._rows[-1], "not started", text)
            return
        self._active_iface = iface
        self._run_btn.setEnabled(False)
        self._tell("starting", f"<b>DPDK ready.</b> Starting the flow on "
                               f"<code>{html.escape(iface)}</code>…")

        # Compose the streams dict the server expects.
        self._sent = stream = _build_sample_stream(
            iface,
            frame_size=self._frame_size.value(),
            src_ip=self._src_ip.text(),
            dst_ip=self._dst_ip.text(),
            dst_port=self._dst_port.value(),
            rate_pps=self._rate_pps.value(),
            src_mac=self._src_mac.text(),
            dst_mac=self._dst_mac.text(),
            tx_cores=self._tx_cores.value(),
        )
        self._active_stream_id = stream["stream_id"]
        payload = {"streams": {iface: [stream]}}

        Worker = _api_worker()
        w = Worker(
            method="POST",
            url=f"{self._server_url}/api/traffic/start",
            json=payload,
            timeout=30,
        )
        w.done.connect(self._on_blast_started)
        self._starting = w
        self._workers.append(w)
        w.start()
        self.flow_changed.emit()

    def _tell(self, state: str, text: str) -> None:
        """Say how the flow is. Only when that changes: the text can be
        selected and copied."""
        if state != self._state:
            self._state = state
            self._detail.setText(text)

    def _what_is_sent(self) -> str:
        sent = self._sent
        rate = sent.get("stream_pps_rate")
        return (f"{sent.get('frame_size')}-byte UDP packets "
                f"{sent.get('src_ip')} → {sent.get('dst_ip')}:"
                f"{sent.get('udp_destination_port')}, "
                f"{_pps(rate) if rate else 'line rate'}.")

    def _on_blast_started(self, data, err) -> None:
        self._starting = None
        error = answer_error(data, err)
        name = html.escape(self._active_iface or "")
        if not error and "started_streams" in data:
            # The answer is 200 also when a stream did not start.
            mine = [r for r in data["started_streams"] or []
                    if isinstance(r, dict)
                    and r.get("stream_id") == self._active_stream_id]
            if not mine:
                error = "The server did not start it and gave no reason."
            elif mine[0].get("error"):
                error = str(mine[0]["error"])
        # Without an answer in time it may have started.
        if error and "timed out" not in str(err).lower():
            self._forget_flow()
            self._stats_label.hide()
            self._tell("failed", colored(
                "bad", f"The flow on {name} did not start: "
                       f"{html.escape(error)}", self))
            self._button("Start Flow Again", self._on_restart_flow)
            QMessageBox.warning(
                self, "Flow Start Failed",
                f"The flow on {self._active_iface} did not start:\n\n"
                f"{error}",
            )
            return

        # So the operator can shut the flow off without diving into
        # the Streams tab.
        self._tell("started", (
            f"The server does not say yet whether the flow on <b>{name}</b> "
            f"started." if error else
            f"The server started the flow on <b>{name}</b>. Waiting for its "
            f"first packets…"))
        self._button("Stop Flow", self._on_stop_flow)

        # v0.3.11: kick the per-stream stats poll. 2 s cadence
        # matches the rest of the app's stats refresh; cheap GET so
        # no rate-limit concerns. Stats label was hidden during
        # setup; reveal + start populating.
        self._stats_label.setText(
            "Waiting for first stats sample (≤2 s)…"
        )
        self._stats_label.show()
        self._last_tx_count = self._tx_stall_ticks = self._no_answer = 0
        self._seen = False
        self._started_at = time.monotonic()
        self._stats_timer = QTimer(self)
        self._stats_timer.setInterval(2000)
        self._stats_timer.timeout.connect(self._poll_stream_stats)
        self._stats_timer.start()
        # Fire one immediately so the operator doesn't wait the
        # full 2 s for first feedback.
        QTimer.singleShot(200, self._poll_stream_stats)

    # ─────────────────────────────── how the flow is

    def _poll_stream_stats(self):
        """Ask the server how the flow is. Without a status in the request:
        a flow that has ended is listed for some minutes then."""
        asked = self._active_stream_id
        if not asked:
            return
        Worker = _api_worker()
        w = Worker(
            method="GET",
            url=f"{self._server_url}/api/streams/stats",
            timeout=5,
        )

        def answered(data, err):
            if self._active_stream_id == asked:
                self._on_stream_stats(data, err)
        w.done.connect(answered)
        self._workers.append(w)
        w.start()

    def _on_stream_stats(self, data, err):
        if self._stopping:
            return          # its answer says how that went
        name = html.escape(self._active_iface or "")
        if answer_error(data, err):
            self._no_answer += 1
            if self._no_answer >= 3:
                self._stats_label.setText(colored(
                    "warn", "No numbers: the server does not answer.", self))
                self._tell("no answer", colored(
                    "warn", f"<b>The server does not answer.</b> The flow on "
                            f"{name} may still run there.", self))
            return
        self._no_answer = 0
        ours = next(
            (s for s in data.get("active_streams") or []
             if isinstance(s, dict)
             and s.get("stream_id") == self._active_stream_id),
            None,
        )
        ended = ours is None and self._seen
        if ours is not None:
            self._seen = True
            self._last_tx_count = int(ours.get("tx_count") or 0)
            # Older servers list only what runs, without a status.
            ended = str(ours.get("status") or "Running").lower() != "running"
        elif not self._seen:
            waited = time.monotonic() - (self._started_at or time.monotonic())
            ended = waited > 10
            self._stats_label.setText(
                "The flow is not in the tracker of the server yet…")
        if ended:
            self._flow_ended()
        elif ours is not None:
            self._show_rate(ours, name)

    def _flow_ended(self) -> None:
        """It ended on the server, and not by the Stop button here."""
        name = html.escape(self._active_iface or "")
        sent = self._last_tx_count
        self._forget_flow()
        self._stats_label.setText(f"Packets sent: {sent:,}")
        self._tell("ended", colored(
            "bad", f"<b>The flow on {name} has ended.</b>", self) + (
            " It was not stopped here. Somebody else may have stopped it, or "
            "its sender on the server ended with an error." if sent else
            " No packet was sent: its sender on the server ended with an "
            "error. The log of the server says why. Often the link of the "
            "card is down, or there are too few hugepages.")
            + " <b>Start Flow Again</b> tries it once more.")
        self._button("Start Flow Again", self._on_restart_flow)

    def _show_rate(self, ours: dict, name: str) -> None:
        tx_rate = float(ours.get("tx_rate") or 0.0)
        frame_size = int(ours.get("frame_size") or 64)

        # v0.3.11: tx-stall watchdog. Stream is in the tracker but
        # not transmitting. Warn after ~6 s of zero TX instead of
        # silently showing 0 packets forever.
        if self._last_tx_count == 0 and tx_rate == 0:
            self._tx_stall_ticks += 1
            if self._tx_stall_ticks >= 3:
                self._stats_label.setText(colored(
                    "bad", f"<b>The flow runs on the server, but is not "
                           f"transmitting</b> after "
                           f"~{self._tx_stall_ticks * 2} s.", self))
                self._tell("silent", colored(
                    "bad", f"<b>The flow on {name} sends nothing.</b>", self)
                    + " Often the link of the card is down, or there are too "
                      "few hugepages. The log of the server says more.")
                return
        else:
            # Got real TX — reset the stall counter.
            self._tx_stall_ticks = 0
            self._tell("runs", colored(
                "ok", f"<b>✓ The flow runs on {name}.</b>", self)
                + f" {self._what_is_sent()} <b>Stop Flow</b> ends it; closing "
                  f"this window ends it too.")
        engine_badge = (
            colored("ok", "DPDK", self) if ours.get("dpdk_enable")
            else colored("warn", "Scapy (fell back)", self)
        )
        wanted = self._sent.get("stream_pps_rate")
        # tx_rate is in packets per second.
        self._stats_label.setText(
            f"<b>TX:</b> {_pps(tx_rate)}"
            f"{f' of {_pps(wanted)} wanted' if wanted else ''}  ·  "
            f"""{_in_units(tx_rate * frame_size * 8,
                           ('bps', 'Kbps', 'Mbps', 'Gbps', 'Tbps'))}  ·  """
            f"{self._last_tx_count:,} packets total  ·  "
            f"engine: {engine_badge}"
        )

    def _stop_stats_poll(self):
        """Halt the stats poll timer. Safe to call from anywhere."""
        if self._stats_timer is not None:
            try:
                self._stats_timer.stop()
            except Exception:
                pass
            self._stats_timer = None

    # ─────────────────────────────── flow stop

    def _on_stop_flow(self) -> None:
        flow = self.running_flow()
        if flow is None or self._stopping:
            return
        if self._starting is not None:
            # A stop that overtakes the start would stop nothing.
            self._starting.done.connect(lambda *_: self._on_stop_flow())
            return
        self._stopping = True
        self._run_btn.setEnabled(False)
        self._tell("stopping", "Stopping the flow…")
        Worker = _api_worker()
        w = Worker(
            method="POST",
            url=f"{self._server_url}/api/traffic/stop",
            json=_stop_request(flow),
            timeout=15,
        )
        w.done.connect(self._on_blast_stopped)
        self._workers.append(w)
        w.start()

    def _on_blast_stopped(self, data, err) -> None:
        self._stopping = False
        error = answer_error(data, err)
        # A 200 does not mean that something was stopped. Newer servers say
        # when the flow did not run any more.
        gone = not error and (self._active_stream_id
                              in (data.get("not_found") or []))
        if not error and not gone and not data.get("stopped"):
            error = "The server answered, but didn't actually stop the flow."
        name = html.escape(self._active_iface or "")
        if error:
            self._tell("not stopped", colored(
                "bad", f"<b>The flow on {name} still runs.</b> "
                       f"{html.escape(error)}", self)
                + " <b>Stop Flow</b> tries again.")
            self._button("Stop Flow", self._on_stop_flow)
            return
        self._forget_flow()
        self._tell("stopped", (
            f"The flow on {name} had already ended." if gone else
            colored("ok", f"<b>✓ The flow on {name} is stopped.</b>", self))
            + " <b>Start Flow Again</b> sends with the settings above."
            + (f"<br><br>{name} stays bound to DPDK: Linux cannot use it. "
               f"<b>Unbind NIC…</b> gives it back."
               if card_needs_vfio(self._used_card or {}) else ""))
        # v0.3.11: show the final totals so the operator sees the
        # lifetime counters one last time.
        self._stats_label.setText(
            f"<b>Stopped.</b> Final TX: {self._last_tx_count:,} packets.")
        # Same dialog, same NIC, same bound state — no need to re-run
        # the whole orchestrator.
        self._button("Start Flow Again", self._on_restart_flow)

    def _on_restart_flow(self) -> None:
        """Send again on the same card. A fresh stream-id is made."""
        self._on_dpdk_ready(self._active_iface)

    # ─────────────────────────────── window close cleanup

    def closeEvent(self, ev):
        if not self.isVisible():        # else done() does it
            self._stop_flow_on_close()
        super().closeEvent(ev)

    def done(self, result) -> None:
        """Escape and the Close button end here without a closeEvent."""
        super().done(result)
        self._stop_flow_on_close()

    def _stop_flow_on_close(self) -> None:
        """The flow ends with its window. The main window does it, and says
        so when it does not work: nothing else here knows the flow."""
        flow, starting = self.running_flow(), self._starting
        self._forget_flow()
        if flow is not None:
            stop = getattr(self.parent(), "stop_blast_flow", None) or stop_flow
            stop(flow, starting=starting)
