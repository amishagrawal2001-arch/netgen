"""Blast a RDMA Flow dialog — v0.3.12.

Two-TG (or loopback) perftest orchestrator. The standalone "Blast a
RDMA Flow" entrypoint from the RDMA menu: pick a server-side TG +
RDMA device, pick a client-side TG + device, pick a test (Send /
Write / Read × BW / Latency), click Start. We:

  1. Generate a shared handshake_id (uuid4).
  2. POST /api/rdma/perftest/start to the server-side TG with
     role="server"+handshake_id. It returns listen_addr+listen_port.
  3. POST /api/rdma/perftest/start to the client-side TG with
     role="client"+handshake_id+peer_addr=<server's listen_addr>.
  4. Both halves run independently (perftest's own TCP handshake
     completes over the listen_port). Starting, polling, stopping and
     what is left when the window is closed: widgets/rdma_run.py.

Same multi-instance shape as Blast a DPDK Flow:
  * Non-modal (operator works the main window while the test runs).
  * Cascade window positions when multiple dialogs are open.
  * Sibling-iface conflict warning (same device, two perftest jobs
    on one HCA — drivers usually handle this fine but it's worth a
    heads-up).

No DPDK make-ready prereq — RDMA is always-on once rdma-core is
loaded, so this dialog is a pure orchestrator. If perftest isn't
installed on either TG, we surface that as a blocking error before
the operator touches any other field.
"""

from __future__ import annotations

import logging
import uuid
from html import escape
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from PyQt5.QtCore import Qt, QTimer

from PyQt5.QtGui import QFont, QTextCursor
from PyQt5.QtWidgets import (
    QCheckBox, QComboBox, QDialogButtonBox, QGridLayout, QGroupBox,
    QHBoxLayout, QLabel, QLineEdit, QMessageBox, QProgressBar, QPushButton,
    QSpinBox, QTextEdit, QVBoxLayout, QWidget,
)

from utils.rdma_results import VALUES, add_up, gid_rows, gid_text, is_number
from widgets.rdma_run import (
    GROUP_STYLE, CardPort, Half, RdmaRunWindow, Tinted, Worker, answer_error,
    card_problem, format_cpus, hint, probe_url, tint, wrap,
)
from widgets.scroll_body import scroll_body

logger = logging.getLogger(__name__)


# ─────────────────────────────────── defaults

# Match the Blast DPDK Flow / template library defaults so packet
# captures from all three line-rate test paths align on the wire.
_DEFAULT_MSG_SIZE = 65536           # 64 KiB — perftest's own default
_DEFAULT_QP_COUNT = 1
_DEFAULT_DURATION_SECS = 30
_DEFAULT_MTU_CODE = 5               # perftest -m 5 → 4096 B payload MTU
_DEFAULT_TX_DEPTH = 128

# Test catalog: id → (display label, group)
# Atomic ops deliberately omitted from v1 — too HCA-specific (many
# adapters reject them, surfacing as a confusing perftest exit-1).
_TESTS: List[Tuple[str, str, str]] = [
    ("send_bw",   "Send — Bandwidth",       "Bandwidth"),
    ("write_bw",  "RDMA Write — Bandwidth", "Bandwidth"),
    ("read_bw",   "RDMA Read — Bandwidth",  "Bandwidth"),
    ("send_lat",  "Send — Latency",         "Latency"),
    ("write_lat", "RDMA Write — Latency",   "Latency"),
    ("read_lat",  "RDMA Read — Latency",    "Latency"),
]

# perftest -m encoding (only the values that are universally accepted).
_MTU_OPTIONS: List[Tuple[int, str]] = [
    (1,  "256 B"),
    (2,  "512 B"),
    (3,  "1024 B"),
    (4,  "2048 B"),
    (5,  "4096 B  (default)"),
]

# v0.3.19: tooltip on the IB-port spinbox in the Devices group.
# The field maps to perftest's -i flag and matters only on the
# uncommon HCAs where ONE IB device exposes MULTIPLE physical ports.
# Modern Mellanox CX-5/6/7 + Bluefield expose each port as its OWN
# device (mlx5_0, mlx5_1, …), so the spinbox should stay at 1 for
# the vast majority of users — this tooltip explains why.
_PORT_FIELD_TOOLTIP = (
    "Physical port on the HCA (perftest -i <N>).\n\n"
    "Almost always 1 on modern Mellanox hardware:\n"
    "ConnectX-5/6/7 + Bluefield expose each physical port as its "
    "OWN IB device (mlx5_0, mlx5_1, …), so picking the device "
    "already picks the port. Leave this at 1.\n\n"
    "Only bump above 1 if your HCA exposes multiple ports under "
    "ONE device (older ConnectX-3 in dual-port mode, some pure-IB "
    "firmware, or Intel irdma cards). In that case the device "
    "combo's label shows port2=ACTIVE alongside port1=ACTIVE."
)


# ─────────────────────────────────── small per-side helper

def _api_worker():
    """Late import — the worker lives next to the menu handler, which
    in turn imports widgets. Late import breaks the cycle."""
    from traffic_client.dpdk_menu_actions import _DpdkApiWorker
    return _DpdkApiWorker


def unless_gone(window, on_done):
    """on_done() for an answer that can come after the window was closed. Then
    the window is deleted, and its labels raise an error."""
    from PyQt5 import sip

    def answered(*answer):
        if not (isinstance(window, sip.wrapper) and sip.isdeleted(window)):
            on_done(*answer)
    return answered


def _post_async(parent: QObject, url: str, body: dict, on_done) -> None:
    """Fire-and-forget POST via the reusable _DpdkApiWorker QThread.
    on_done(data: Optional[dict], err: str)."""
    W = _api_worker()
    w = W("POST", url, json=body, timeout=15)
    w.done.connect(unless_gone(parent, on_done))
    # Hold a ref on the parent so GC doesn't kill it mid-flight.
    if not hasattr(parent, "_rdma_workers"):
        parent._rdma_workers = set()
    parent._rdma_workers.add(w)
    w.done.connect(lambda *_a, _w=w: parent._rdma_workers.discard(_w))
    w.start()


def _detect_same_subnet_trap(srv_probe: dict, cli_probe: dict):
    """v0.5.152: given two `/api/rdma/probe` responses, detect if
    their kernel ifaces share an IPv4 subnet — the classic same-
    host loopback routing trap that prevents QP→RTR.

    Returns (trapped: bool, shared_net: str | None). When True,
    `shared_net` is the offending CIDR network string (e.g.
    "10.10.0.0/24") to surface in the confirm dialog.

    Treats DOWN ports as "no trap" — there's a different problem
    to fix first (link state). v0.5.153: `_detect_start_blockers`
    catches DOWN ports and missing IPs separately.
    """
    import ipaddress as _ip
    if srv_probe and srv_probe.get("hca") and all(
            srv_probe.get(k) == (cli_probe or {}).get(k) for k in ("hca", "ib_port")):
        return False, None      # one card on both ends: nothing is routed
    srv_ips = (srv_probe or {}).get("ip_addresses") or []
    cli_ips = (cli_probe or {}).get("ip_addresses") or []
    if not srv_ips or not cli_ips:
        return False, None
    srv_nets = set()
    for cidr in srv_ips:
        # Skip IPv6 — RoCEv2-IPv4 GIDs are the common case and
        # IPv6 GIDs don't suffer this trap in the same way.
        if ":" in cidr.split("/")[0]:
            continue
        try:
            srv_nets.add(str(_ip.IPv4Interface(cidr).network))
        except Exception:
            continue
    for cidr in cli_ips:
        if ":" in cidr.split("/")[0]:
            continue
        try:
            net = str(_ip.IPv4Interface(cidr).network)
        except Exception:
            continue
        if net in srv_nets:
            return True, net
    return False, None


def _detect_start_blockers(srv_probe: dict, cli_probe: dict):
    """v0.5.153: broader detection. Returns (reason, detail) where
    reason is one of:
      * `"probe_failed"` — either probe had an error key (network
        flake, server down, etc).
      * `"down_port"`    — at least one port is not ACTIVE; perftest
        will fail at QP→RTR with no auto-fix possible.
      * `"no_card"`      — the server does not know a card, or the card
        has no network interface that could get an address. Not
        auto-fixable.
      * `"missing_ip"`   — at least one iface has no IP address (IPv4
        or IPv6) besides the link-local one. AUTO-fixable via
        test_ifaces/configure.
      * `"same_subnet"`  — both ifaces in one IPv4 subnet on the
        same host; routing-via-lo trap. AUTO-fixable.
      * `None`           — clean; proceed with start.

    `detail` is a short string the confirm dialog substitutes into
    its message (the shared subnet, the DOWN port name, etc).

    Order matters: probe_failed and down_port are surfaced BEFORE
    missing_ip / same_subnet because they can't be auto-fixed.
    """
    # 1. Probe errors take precedence.
    for side, p in (("server", srv_probe), ("client", cli_probe)):
        if not p or p.get("error"):
            return "probe_failed", f"{side}: {p.get('error') if p else 'no data'}"
    # 2. DOWN ports — no auto-fix.
    for side, p in (("server", srv_probe), ("client", cli_probe)):
        state = (p.get("state") or "").upper()
        if state and state != "ACTIVE":
            return "down_port", (
                f"{p.get('hca', '?')} on {side} is {state}"
            )
    # 3. A card that can't get an address. InfiniBand needs none.
    for side, p in (("server", srv_probe), ("client", cli_probe)):
        problem = card_problem(p)
        if problem and "infiniband" not in str(p.get("link_layer") or "").lower():
            return "no_card", f"{side.capitalize()} side: {problem}"
    # 4. Missing address — auto-fixable.
    for side, p in (("server", srv_probe), ("client", cli_probe)):
        if all(a.lower().startswith("fe80") for a in p.get("ip_addresses") or []):
            return "missing_ip", (
                f"{p.get('kernel_iface') or p.get('hca') or '?'} on {side} has no IP address"
            )
    # 5. Same-subnet trap.
    trapped, net = _detect_same_subnet_trap(srv_probe, cli_probe)
    if trapped:
        return "same_subnet", net
    return None, None


def _get_async(parent: QObject, url: str, on_done, *, timeout: float = 5.0) -> None:
    W = _api_worker()
    w = W("GET", url, timeout=timeout)
    w.done.connect(unless_gone(parent, on_done))
    if not hasattr(parent, "_rdma_workers"):
        parent._rdma_workers = set()
    parent._rdma_workers.add(w)
    w.done.connect(lambda *_a, _w=w: parent._rdma_workers.discard(_w))
    w.start()


# Imported lazily to keep the module loadable in pure-test envs.
try:
    from PyQt5.QtCore import QObject  # noqa: F401
except ImportError:  # pragma: no cover
    QObject = object  # type: ignore


# ─────────────────────────────────── dialog


class _Stats(QTextEdit):
    """The lines of Live stats. The last one can count: it is replaced
    instead of a new line every time."""

    def __init__(self):
        super().__init__()
        self.setReadOnly(True)
        self._counting = False

    def _end(self) -> QTextCursor:
        cursor = QTextCursor(self.document())
        cursor.movePosition(QTextCursor.End)
        return cursor

    def log(self, text: str) -> None:
        cursor = self._end()
        if self._counting:
            cursor.movePosition(QTextCursor.StartOfBlock)
            cursor.insertText(text + "\n")
        else:
            cursor.insertText(text if self.document().isEmpty() else "\n" + text)

    def count(self, text: str) -> None:
        self.end_count()
        self.log(text)
        self._counting = True

    def end_count(self) -> None:
        if self._counting:
            cursor = self._end()
            cursor.movePosition(QTextCursor.StartOfBlock, QTextCursor.KeepAnchor)
            cursor.removeSelectedText()
            cursor.deletePreviousChar()
            self._counting = False


class RdmaBlastFlowDialog(RdmaRunWindow):
    """Pick two TGs + a test + params, fire perftest on both sides."""

    def __init__(
        self,
        server_tg_url: str,
        client_tg_url: Optional[str] = None,
        *,
        server_tg_label: str = "Server TG",
        client_tg_label: str = "Client TG",
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Blast a RDMA Flow")
        # The bar with the result fits on one line.
        self.setMinimumWidth(920)
        # Non-modal so multiple Blast RDMA dialogs can run in parallel
        # (matches Blast DPDK Flow shape; operator can fan out tests
        # across NIC pairs without leaving the menu).
        self.setWindowModality(Qt.NonModal)

        self._server_tg_url = server_tg_url.rstrip("/")
        # client_tg_url defaults to the same TG → loopback test, which
        # perftest fully supports (server + client on same host).
        self._client_tg_url = (client_tg_url or server_tg_url).rstrip("/")
        self._server_tg_label = server_tg_label
        self._client_tg_label = client_tg_label

        # /api/rdma/devices per side, by HCA name, for the report.
        self._device_payloads: Dict[str, Dict[str, Dict[str, Any]]] = {
            "server": {}, "client": {},
        }
        # What the run that was started last uses. The fields can change.
        self._run_cards: Dict[str, CardPort] = {}
        self._run_gids: Dict[str, int] = {}
        self._run_opts: Dict[str, Any] = {}
        # Sibling iface guard — wired by the menu handler the same way
        # DpdkBlastFlowDialog does it.
        self._sibling_iface_provider = lambda: set()
        # While perftest is missing on a TG its server may still be
        # installing it: ask every 5 s, for up to 2 min.
        self._perftest_retry_timer: Optional[QTimer] = None
        self._perftest_retry_attempts: int = 0
        self._perftest_missing_sides: set = set()

        self._build_ui()
        self._probe_both_sides()

    # ─────────── construction

    def _build_ui(self) -> None:
        # v0.3.19 compact + professional refresh:
        #   - Header trimmed from 4-sentence paragraph to title + 1-line subtitle.
        #   - Tighter group-box stylesheet (smaller titles, 4-px paddings).
        #   - Endpoints: single inline strip (no 2-row grid).
        #   - Devices: 2 rows, fixed-width spinboxes for the IB-port field.
        #   - Test params: 2-column grid (4 rows of pairs + 1 row of checkboxes)
        #     instead of an 8-row vertical form — fits ~40% less vertical space.
        #   - Action row: Start/Stop + inline status label on one row,
        #     reclaims ~20px below.
        # Functionality identical — every spinbox / combo / tooltip preserved.
        root = QVBoxLayout(self)
        # v0.5.160 followup compaction: tighter root margins +
        # spacing matching the Topology dialog's pass.
        root.setContentsMargins(8, 6, 8, 6)
        root.setSpacing(4)

        self.setStyleSheet(GROUP_STYLE)

        # v0.5.160 followup: dropped the header banner — the
        # window title already says "Blast a RDMA Flow", and the
        # ib_*_bw / handshake_id subtitle belonged in Help, not
        # stealing a row of vertical real estate.

        # ── Endpoints (compact inline strip). When loopback, collapse
        # the Client TG line entirely since it's identical.
        same_tg = self._server_tg_url == self._client_tg_url
        tg_box = QGroupBox("Endpoints")
        tg_grid = QGridLayout(tg_box)
        tg_grid.setHorizontalSpacing(6)
        tg_grid.setVerticalSpacing(2)
        tg_grid.setContentsMargins(8, 4, 8, 4)
        tg_grid.addWidget(QLabel("<b>Server TG</b>"), 0, 0, Qt.AlignRight)
        tg_grid.addWidget(
            QLabel(f"<code>{self._server_tg_label} → {self._server_tg_url}</code>"),
            0, 1,
        )
        if same_tg:
            tg_grid.addWidget(
                hint("<i>(loopback — client TG is the same host)</i>"),
                1, 0, 1, 2,
            )
        else:
            tg_grid.addWidget(QLabel("<b>Client TG</b>"), 1, 0, Qt.AlignRight)
            tg_grid.addWidget(
                QLabel(f"<code>{self._client_tg_label} → {self._client_tg_url}</code>"),
                1, 1,
            )
        tg_grid.setColumnStretch(1, 1)
        root.addWidget(tg_box)

        # ── Device picks. Two combos, fixed-width port spinboxes.
        dev_box = QGroupBox("Devices")
        dev_grid = QGridLayout(dev_box)
        dev_grid.setHorizontalSpacing(6)
        dev_grid.setVerticalSpacing(4)
        dev_grid.setContentsMargins(8, 4, 8, 4)
        dev_grid.addWidget(QLabel("Server device:"), 0, 0, Qt.AlignRight)
        self._server_device_combo = QComboBox()
        self._server_device_combo.setMinimumWidth(220)
        self._server_device_combo.addItem("(probing…)", userData=None)
        dev_grid.addWidget(self._server_device_combo, 0, 1)
        dev_grid.addWidget(QLabel("Port:"), 0, 2, Qt.AlignRight)
        self._server_port_spin = QSpinBox()
        self._server_port_spin.setRange(1, 8)
        self._server_port_spin.setValue(1)
        self._server_port_spin.setFixedWidth(56)
        self._server_port_spin.setToolTip(_PORT_FIELD_TOOLTIP)
        dev_grid.addWidget(self._server_port_spin, 0, 3)
        self._gid_combos = {"server": QComboBox(), "client": QComboBox()}
        for combo in self._gid_combos.values():
            combo.setMaximumWidth(300)
            combo.setMinimumContentsLength(26)
            combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            combo.setToolTip(
                "GID index (perftest -x): the address of the card that the test "
                "uses. RoCE v2 is the usual one, RoCE v1 does not pass routers. "
                "Automatic takes the RoCE v2 entry of the card's IPv4 address, "
                "else of its IPv6 address."
            )

        dev_grid.addWidget(QLabel("Client device:"), 1, 0, Qt.AlignRight)
        self._client_device_combo = QComboBox()
        self._client_device_combo.setMinimumWidth(220)
        self._client_device_combo.addItem("(probing…)", userData=None)
        dev_grid.addWidget(self._client_device_combo, 1, 1)
        dev_grid.addWidget(QLabel("Port:"), 1, 2, Qt.AlignRight)
        self._client_port_spin = QSpinBox()
        self._client_port_spin.setRange(1, 8)
        self._client_port_spin.setValue(1)
        self._client_port_spin.setFixedWidth(56)
        self._client_port_spin.setToolTip(_PORT_FIELD_TOOLTIP)
        dev_grid.addWidget(self._client_port_spin, 1, 3)

        _hca_tip = (
            "device = RDMA HCA name (e.g. mlx5_0) — the InfiniBand "
            "verbs device, NOT an Ethernet interface (ens2f0np0). "
            "perftest addresses the HCA directly via libibverbs."
        )
        self._server_device_combo.setToolTip(_hca_tip)
        self._client_device_combo.setToolTip(_hca_tip)
        dev_grid.addWidget(
            hint("device = RDMA HCA (mlx5_0), not iface (ens2f0np0)."), 2, 0, 1, 4)

        # v0.5.147: Loopback shortcut. Same-host loopback is the
        # canonical RDMA smoke test (`ib_send_bw -d mlx5_0` on both
        # sides). Operator wanted one-click setup rather than
        # picking the same device twice manually. The button copies
        # the server-side selection (device + IB port) onto the
        # client side. Only meaningful when server and client TG
        # are the same host — disabled otherwise via the
        # `same_tg` check above.
        # v0.5.160 followup: shorter label — tooltip still
        # explains the full semantics.
        self._loopback_btn = QPushButton("↔  Same-HCA loopback")
        self._loopback_btn.setToolTip(
            "Mirrors the server-side device + IB port onto the "
            "client side. The canonical RDMA smoke test: both "
            "perftest processes use the SAME HCA, the verbs layer "
            "bounces packets internally, no wire/switch needed.\n\n"
            "Use this first when troubleshooting — if same-HCA "
            "loopback fails, the issue is in the RDMA stack itself "
            "(GID, port state, driver) not link reachability."
        )
        self._loopback_btn.setEnabled(same_tg)
        if not same_tg:
            self._loopback_btn.setToolTip(
                "Disabled: loopback requires server and client TG "
                "to be the same host. Select one TG in the server "
                "tree and reopen this dialog."
            )
        self._loopback_btn.clicked.connect(self._mirror_server_to_client)
        dev_grid.addWidget(self._loopback_btn, 3, 0, 1, 2)

        # v0.5.149: Two-HCA same-host shortcut. Matches the toggle
        # added to the Topology dialog's same-host picker in
        # v0.5.148. When the operator wants to test the path
        # between sibling RoCE devices on one box (rocep…f0 ↔
        # rocep…f1), this button picks the NEXT available device
        # on the client side relative to the server's pick.
        self._other_hca_btn = QPushButton("↔  Two-HCA same host")
        self._other_hca_btn.setToolTip(
            "Same TG, DIFFERENT HCAs. Picks the next available "
            "device on the client side (e.g. server=rocep…f0 → "
            "client=rocep…f1). Tests the wire/driver path between "
            "two RoCE devices on one host — requires a loopback "
            "cable, shared switch, or firmware internal port-to-"
            "port loopback.\n\n"
            "Use this AFTER same-HCA loopback succeeds. If "
            "loopback works but this fails, the RDMA stack is "
            "healthy and the issue is link reachability between "
            "the two HCAs (PFC config, cabling, GID mismatch)."
        )
        self._other_hca_btn.setEnabled(same_tg)
        if not same_tg:
            self._other_hca_btn.setToolTip(
                "Disabled: same-host two-HCA test requires server "
                "and client TG to be the same host. Select one "
                "TG in the server tree and reopen this dialog."
            )
        self._other_hca_btn.clicked.connect(self._pick_other_hca_for_client)
        dev_grid.addWidget(self._other_hca_btn, 3, 2, 1, 2)

        dev_grid.setColumnStretch(1, 1)
        for side, combo, spin in (
            ("server", self._server_device_combo, self._server_port_spin),
            ("client", self._client_device_combo, self._client_port_spin),
        ):
            combo.currentIndexChanged.connect(lambda _i, s=side: self._on_card_changed(s))
            spin.valueChanged.connect(lambda _v, s=side: self._on_card_changed(s))
            self._show_gids(side)
        root.addWidget(dev_box)

        # ── Test parameters — 2-column grid. Was an 8-row vertical
        # QFormLayout; now 4 rows of (label/widget, label/widget)
        # pairs + 1 row for the two checkboxes. Same widgets, same
        # tooltips, same handlers; just denser.
        test_box = QGroupBox("Parameters")
        tg = QGridLayout(test_box)
        tg.setHorizontalSpacing(8)
        # v0.5.152: compact further — operator wanted more vertical
        # room for the Live stats panel below. Tighten spacings and
        # margins; shrink the spinbox fixed widths.
        # v0.5.160: operator screenshot showed v0.5.159's bump to
        # 8 was adding visible whitespace, not the kissing I
        # imagined. Back to 2 (the v0.5.152 baseline). Buttons in
        # row 2/3 (Verify, Max BW) get their row height capped
        # below so they don't push the rows taller than the bare
        # spinbox rows.
        tg.setVerticalSpacing(2)
        tg.setHorizontalSpacing(6)
        tg.setContentsMargins(8, 4, 8, 4)

        # Pre-build every widget, then place them in pairs.
        self._test_combo = QComboBox()
        for tid, label, _group in _TESTS:
            self._test_combo.addItem(label, userData=tid)
        self._test_combo.setToolTip(
            "ib_send_bw / ib_write_bw / ib_read_bw drive bandwidth tests.\n"
            "ib_send_lat / ib_write_lat / ib_read_lat drive latency tests "
            "(single-op ping-pong; pps will be low — that's the point)."
        )
        # v0.5.160 followup: cap so the col 1 stretch doesn't pull
        # the combo across half the dialog. Same fix as Topology.
        self._test_combo.setMaximumWidth(300)

        # v0.5.181 M-RE-1 followup: "Run all test types" mode.
        # Tick → dialog cycles through ALL six perftest tests in
        # _TESTS order, each repeated `iterations` times. Total
        # runs = 6 × iterations. Each test's results land as its
        # own run-card in the exported report — operators get a
        # Spirent/Ixia-style "test suite" pass in one click.
        self._run_all_check = QCheckBox("Run all tests")
        self._run_all_check.setToolTip(
            "Cycle through every perftest test type (send_bw, "
            "write_bw, read_bw, send_lat, write_lat, read_lat) "
            "in sequence. Each test is repeated by the "
            "Iterations spinbox, so iterations=3 + Run all = "
            "18 total runs.\n\n"
            "Test combo is disabled while the queue runs; the "
            "combo updates to show the current test for visual "
            "feedback. Sweep stays on for *_lat, silently "
            "ignored on *_bw."
        )

        self._mtu_combo = QComboBox()
        for code, label in _MTU_OPTIONS:
            self._mtu_combo.addItem(label, userData=code)
        self._mtu_combo.setCurrentIndex(len(_MTU_OPTIONS) - 1)  # 4096 B
        self._mtu_combo.setToolTip(
            "perftest -m. MUST match the HCA's active_mtu — pick a value "
            "ABOVE active_mtu and the run fails with a clear error from "
            "perftest. Default 4096 B works on most modern RoCE adapters."
        )
        self._mtu_combo.setMaximumWidth(300)

        self._msg_size_spin = QSpinBox()
        self._msg_size_spin.setRange(2, 16 * 1024 * 1024)
        self._msg_size_spin.setSingleStep(1024)
        self._msg_size_spin.setValue(_DEFAULT_MSG_SIZE)
        self._msg_size_spin.setSuffix(" B")
        self._msg_size_spin.setFixedWidth(100)
        self._msg_size_spin.setToolTip(
            "Bytes per posted operation (-s). Larger = higher BW per op, "
            "fewer ops/sec. 64 KiB is perftest's own default and a good "
            "balance for RoCE/IB."
        )

        self._tx_depth_spin = QSpinBox()
        self._tx_depth_spin.setRange(1, 4096)
        self._tx_depth_spin.setValue(_DEFAULT_TX_DEPTH)
        self._tx_depth_spin.setFixedWidth(100)
        self._tx_depth_spin.setToolTip(
            "TX queue depth (-t). 128 is perftest's default; raise for "
            "more in-flight ops if the BW row shows the link unsaturated."
        )

        self._qp_count_spin = QSpinBox()
        # v0.3.15: raised 1024 → 131072 to match the typical Mellanox
        # ConnectX-7 max_qp ceiling (visible per-device in
        # Tools → RDMA → RDMA Devices).
        self._qp_count_spin.setRange(1, 131072)
        self._qp_count_spin.setValue(_DEFAULT_QP_COUNT)
        self._qp_count_spin.setFixedWidth(100)
        self._qp_count_spin.setToolTip(
            "Parallel QPs (-q). Increase to scale across multiple CPU "
            "cores on the HCA. >1 changes the BW report to per-QP "
            "totals; check perftest output before interpreting.\n\n"
            "Practical envelope:\n"
            "  • 1–16: standard BW scaling\n"
            "  • 32–128: queue saturation, CPU-bound\n"
            "  • 256+: synthetic stress; HCA max_qp shown per device "
            "in Tools → RDMA → RDMA Devices (v0.3.15+)"
        )

        self._duration_spin = QSpinBox()
        self._duration_spin.setRange(1, 3600)
        self._duration_spin.setValue(_DEFAULT_DURATION_SECS)
        self._duration_spin.setSuffix(" sec")
        self._duration_spin.setFixedWidth(100)
        self._duration_spin.setToolTip(
            "Test duration in seconds (-D). When set, takes precedence "
            "over a fixed iteration count."
        )

        # v0.5.160 followup: shorter labels — perftest flags moved
        # to tooltips. Operator-facing names stay clear.
        self._bidir_check = QCheckBox("Bidirectional")
        self._bidir_check.setToolTip("perftest -b")
        self._bidir_check.setToolTip(
            "Run BW in both directions simultaneously. Only meaningful "
            "for the _bw tests."
        )
        self._cpu_util_check = QCheckBox("CPU util")
        self._cpu_util_check.setToolTip("perftest --cpu_util")

        # v0.5.177: Spirent/Ixia-style latency-vs-size sweep. Adds
        # `-a` to perftest so it runs every power-of-2 size from
        # 2 B → 8 MB and emits one row per size with full
        # min/typ/avg/max/stdev/p99/p99.9. Only meaningful for the
        # _lat tests — for _bw a sweep makes the run minutes long
        # without adding insight, so we hide the checkbox there.
        self._sweep_sizes_check = QCheckBox("Sweep sizes (RFC 2544)")
        self._sweep_sizes_check.setToolTip(
            "Run an RFC 2544-style latency characterization: "
            "perftest -a sweeps every power-of-2 message size from "
            "2 B to 8 MB and reports min / typ / avg / max / stdev / "
            "p99 / p99.9 at each size. Spirent/Ixia call this a "
            "'latency-vs-size curve'.\n\n"
            "When enabled: Message size + Duration are ignored; "
            "iterations-per-size from the spinbox to the right is "
            "used instead. Only available on the *_lat tests."
        )
        self._sweep_sizes_check.toggled.connect(self._on_sweep_toggled)
        self._sweep_iters_spin = QSpinBox()
        self._sweep_iters_spin.setRange(100, 100_000)
        self._sweep_iters_spin.setValue(5000)
        self._sweep_iters_spin.setFixedWidth(110)
        self._sweep_iters_spin.setSuffix(" /size")
        self._sweep_iters_spin.setToolTip(
            "Iterations per message size (perftest -n). 5000 is "
            "enough to stabilise t_avg + p99 at small sizes without "
            "the 8 MB tail blowing past 30 s. Drop to 1000 for a "
            "quick characterization; raise to 20000+ for paper-"
            "grade jitter analysis."
        )
        self._sweep_iters_spin.setEnabled(False)  # gated by checkbox

        # Layout — 4 rows × 2 columns + 1 row of checkboxes.
        # Row 0: Test type | MTU
        tg.addWidget(QLabel("Test type:"), 0, 0, Qt.AlignRight)
        # v0.5.181 M-RE-1 followup: pack Test type combo + Run all
        # checkbox into one cell so the layout stays tidy.
        _tt_row = QWidget()
        _tth = QHBoxLayout(_tt_row)
        _tth.setContentsMargins(0, 0, 0, 0)
        _tth.setSpacing(8)
        _tth.addWidget(self._test_combo)
        _tth.addWidget(self._run_all_check)
        _tth.addStretch(1)
        tg.addWidget(_tt_row,              0, 1)
        tg.addWidget(QLabel("MTU:"),       0, 2, Qt.AlignRight)
        tg.addWidget(self._mtu_combo,      0, 3)
        # Row 1: Message size | TX depth
        tg.addWidget(QLabel("Message size:"), 1, 0, Qt.AlignRight)
        tg.addWidget(self._msg_size_spin,     1, 1)
        tg.addWidget(QLabel("TX depth:"),     1, 2, Qt.AlignRight)
        tg.addWidget(self._tx_depth_spin,     1, 3)
        # Row 2: QP count | GID index of the server
        tg.addWidget(QLabel("QP count:"),  2, 0, Qt.AlignRight)
        # v0.5.151: pair the QP spinbox with a "❓ Verify" button
        # that pops a help dialog containing concrete `rdma
        # resource show qp` commands pre-filled with the currently-
        # selected HCAs. Lets the operator confirm that perftest
        # is actually using N QPs without leaving netgen.
        _qp_row = QWidget()
        _qph = QHBoxLayout(_qp_row)
        _qph.setContentsMargins(0, 0, 0, 0)
        _qph.setSpacing(4)
        _qph.addWidget(self._qp_count_spin)
        self._qp_verify_btn = QPushButton("❓ Verify")
        # v0.5.159: was setFixedWidth(78) which clipped "Verify" on
        # macOS Big Sur+ once the system font went taller. Use a
        # min width and let Qt size up naturally for the platform's
        # font metrics.
        self._qp_verify_btn.setMinimumWidth(96)
        # v0.5.160: cap height so the QP-count row matches the
        # bare-spinbox row heights above and below. QPushButton's
        # default sizeHint includes more vertical padding than
        # QSpinBox on macOS — without this cap the QP count row
        # ends up ~6 px taller than the others.
        self._qp_verify_btn.setMaximumHeight(28)
        self._qp_verify_btn.setToolTip(
            "Open a help panel showing commands to verify that "
            "perftest is actually creating qp_count QPs on the "
            "selected HCAs. Commands are pre-filled with the "
            "host + device + port you picked above."
        )
        self._qp_verify_btn.clicked.connect(self._show_qp_verify_help)
        _qph.addWidget(self._qp_verify_btn)
        _qph.addStretch(1)
        tg.addWidget(_qp_row, 2, 1)
        tg.addWidget(QLabel("Server GID index:"), 2, 2, Qt.AlignRight)
        tg.addWidget(self._gid_combos["server"], 2, 3)
        # Row 3: Duration | GID index of the client
        tg.addWidget(QLabel("Duration:"),  3, 0, Qt.AlignRight)
        tg.addWidget(self._duration_spin,  3, 1)
        tg.addWidget(QLabel("Client GID index:"), 3, 2, Qt.AlignRight)
        tg.addWidget(self._gid_combos["client"], 3, 3)
        # v0.5.155: Parallel workers spinbox + 🚀 Max BW button.
        # perftest is single-threaded — for genuine multi-core BW
        # scaling you spawn N processes, each pinned to a
        # different core via taskset. The button auto-picks
        # NUMA-local cores so the worker's CPU + RAM + HCA all
        # share a NUMA node (avoids the cross-NUMA penalty).
        tg.addWidget(QLabel("Parallel workers:"), 4, 2, Qt.AlignRight)
        self._parallel_workers_spin = QSpinBox()
        self._parallel_workers_spin.setRange(1, 64)
        self._parallel_workers_spin.setValue(1)
        self._parallel_workers_spin.setFixedWidth(100)
        self._parallel_workers_spin.setToolTip(
            "Number of perftest processes spawned in parallel, "
            "each pinned to a different CPU core via taskset. For "
            "genuine BW scaling on a single HCA — perftest itself "
            "is single-threaded, so >1 here is the ONLY way to "
            "exceed single-core line rate.\n\n"
            "Click 🚀 Max BW to auto-pick the optimal count based "
            "on the HCA's NUMA topology."
        )
        _pw_row = QWidget()
        _pwh = QHBoxLayout(_pw_row)
        _pwh.setContentsMargins(0, 0, 0, 0)
        _pwh.setSpacing(4)
        _pwh.addWidget(self._parallel_workers_spin)
        self._max_bw_btn = QPushButton("🚀 Max BW")
        # v0.5.159: was setFixedWidth(86) — too narrow on macOS,
        # clipped "Max BW". Use min width so Qt picks per-platform
        # font metrics.
        self._max_bw_btn.setMinimumWidth(108)
        # v0.5.160: cap height so the Parallel-workers row matches
        # the bare-spinbox row heights. Same reason as the QP
        # Verify button cap.
        self._max_bw_btn.setMaximumHeight(28)
        self._max_bw_btn.setToolTip(
            "Query the server's NUMA topology, find the HCA's "
            "home node, and set Parallel workers = number of CPU "
            "cores on that node. Workers run with "
            "`numactl --cpunodebind --membind taskset -c <core>` "
            "so CPU, RAM, and PCIe path all align with the HCA."
        )
        self._max_bw_btn.clicked.connect(self._on_max_bw_clicked)
        _pwh.addWidget(self._max_bw_btn)
        _pwh.addStretch(1)
        tg.addWidget(_pw_row, 4, 3)
        # Row 4: Iterations | Parallel workers. With more than one
        # iteration perftest runs N times, one after the other.
        tg.addWidget(QLabel("Iterations:"), 4, 0, Qt.AlignRight)
        self._iterations_spin = QSpinBox()
        self._iterations_spin.setRange(1, 1000)
        self._iterations_spin.setValue(1)
        self._iterations_spin.setMinimumWidth(80)
        self._iterations_spin.setToolTip(
            "Number of back-to-back perftest runs. After each run "
            "completes its [client] done line, a new run starts "
            "automatically. After all iterations finish, a Σ "
            "summary line shows avg / min / max BW across them.\n\n"
            "Useful for variance characterization (RoCE BW can "
            "swing 5–10% between runs from fabric / PFC effects). "
            "5–20 iterations is a sensible range."
        )
        tg.addWidget(self._iterations_spin, 4, 1)
        # Row 5: checkboxes + sweep controls inline. Order chosen so
        # the latency-sweep group reads as ONE block ("sweep sizes:
        # N per size") rather than two unrelated controls.
        cb_row = QHBoxLayout()
        cb_row.setSpacing(16)
        cb_row.addWidget(self._bidir_check)
        cb_row.addWidget(self._cpu_util_check)
        cb_row.addSpacing(20)
        cb_row.addWidget(self._sweep_sizes_check)
        cb_row.addWidget(self._sweep_iters_spin)
        cb_row.addStretch(1)
        cb_holder = QWidget()
        cb_holder.setLayout(cb_row)
        tg.addWidget(cb_holder, 5, 0, 1, 4)
        # Sweep controls visibility is gated on test type — only
        # *_lat tests benefit from -a. Hook the test combo so the
        # sweep group disables/re-greys when the operator switches.
        self._test_combo.currentIndexChanged.connect(
            self._refresh_sweep_visibility)
        self._refresh_sweep_visibility()
        # Stretch values get the widgets to be wide enough.
        tg.setColumnStretch(1, 1)
        tg.setColumnStretch(3, 1)
        root.addWidget(test_box)

        # ── Action row: Start, Stop, inline status label. One line
        # instead of two (saves vertical space; status reads as part
        # of the action zone, which is the natural place to look
        # after clicking Start).
        action_row = QHBoxLayout()
        action_row.setSpacing(8)
        # v0.5.150: pre-flight check button. Probes both endpoints
        # for port state / IPs / GIDs / same-subnet trap and
        # offers to apply temporary test IPs.
        self._preflight_btn = QPushButton("🔍 Pre-flight check")
        self._preflight_btn.setToolTip(
            "Probe both endpoints for port state, link layer, "
            "IP addresses, and RoCEv2 GIDs. Detects the same-host "
            "same-subnet routing trap and offers temporary test "
            "IPs (runtime only — gone on reboot)."
        )
        self._preflight_btn.clicked.connect(self._on_preflight_clicked)
        action_row.addWidget(self._preflight_btn)
        # The result of every Start is kept and can be saved as one HTML file.
        self._export_btn = QPushButton("📄 Export report…")
        self._export_btn.setToolTip(
            "Save a self-contained HTML report of every run "
            "completed since this dialog opened. Includes per-run "
            "parameters, endpoints, per-worker BW / MsgRate, and "
            "the Σ summary line. Open the file in any browser."
        )
        self._export_btn.clicked.connect(self._on_export_report_clicked)
        action_row.addWidget(self._export_btn)
        self._start_btn = QPushButton("Start")
        self._start_btn.setDefault(True)
        self._start_btn.clicked.connect(self._on_start_clicked)
        self._stop_btn = QPushButton("Stop")
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self._on_stop_clicked)
        action_row.addWidget(self._start_btn)
        action_row.addWidget(self._stop_btn)
        action_row.addSpacing(8)
        self._status_label = wrap(QLabel())
        self._set_status_neutral("Idle. Pick a device on each side and click Start.")
        action_row.addWidget(self._status_label, 1)
        root.addLayout(action_row)

        # ── Elapsed time, against the duration if the test has one.
        prog_row = QHBoxLayout()
        prog_row.setSpacing(8)
        self._progress_label = QLabel("")
        self._progress_label.setStyleSheet("font-weight: 600;")
        self._progress_bar = QProgressBar()
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setTextVisible(True)
        self._progress_bar.setMaximumHeight(14)
        self._progress_widget = QWidget()
        self._progress_widget.setLayout(prog_row)
        prog_row.addWidget(self._progress_label)
        prog_row.addWidget(self._progress_bar, 1)
        self._progress_widget.setVisible(False)
        root.addWidget(self._progress_widget)

        # ── The bar with the result, hidden until a run has ended.
        self._results_card = wrap(QLabel(""))
        self._results_card.setTextFormat(Qt.RichText)
        self._results_card.setVisible(False)
        root.addWidget(self._results_card)

        # ── Live stats panel.
        stats_box = QGroupBox("Live stats")
        sv = QVBoxLayout(stats_box)
        sv.setContentsMargins(6, 4, 6, 6)
        self._stats_view = _Stats()
        mono = QFont("Menlo")
        mono.setStyleHint(QFont.Monospace)
        self._stats_view.setFont(mono)
        # It takes the room that is left: 320 at the opening height, if the
        # screen has it, so that the [client] done line is in view.
        self._stats_view.setMinimumHeight(140)
        self._stats_view.setPlaceholderText(
            "Stats appear here once perftest is running on both sides."
        )
        self._stats_view.textChanged.connect(self._scroll_stats_to_bottom)
        sv.addWidget(self._stats_view)
        root.addWidget(stats_box, 1)

        # Close button at the bottom — uses Qt's standard button box so
        # macOS / Windows / X11 conventions all behave correctly.
        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bb.rejected.connect(self.reject)
        root.addWidget(bb)
        self.resize(self.minimumWidth(), 950)
        self._page = scroll_body(self)

    # ─────────── hook called by menu handler

    def set_sibling_iface_provider(self, fn) -> None:
        """Caller passes a 0-arg callable returning the set of
        (tg_url, device) tuples already claimed by sibling Blast RDMA
        dialogs. We use it to warn the operator before starting a
        second perftest run on the same HCA."""
        self._sibling_iface_provider = fn

    # ─────────── probing

    def _on_side(self, side: str) -> Tuple[str, str, QComboBox, QSpinBox]:
        if side == "server":
            return (self._server_tg_url, self._server_tg_label,
                    self._server_device_combo, self._server_port_spin)
        return (self._client_tg_url, self._client_tg_label,
                self._client_device_combo, self._client_port_spin)

    def _card(self, side: str) -> CardPort:
        """(server, device, port) as chosen now. The device can be ""."""
        url, _label, combo, port = self._on_side(side)
        return url, combo.currentData() or "", int(port.value())

    def _ask_sides(self, path: str, on_done) -> None:
        """GET on both TGs. For loopback (same URL) one answer is for both."""
        for side in ("server", "client"):
            if side == "client" and self._client_tg_url == self._server_tg_url:
                break
            _get_async(self, f"{self._on_side(side)[0]}{path}",
                       lambda data, err, s=side: on_done(s, data, err))

    def _refresh_device_payloads(self) -> None:
        """The report shows the cards as they are when the test starts, with
        the addresses that were just added."""
        self._ask_sides("/api/rdma/devices", self._on_devices_resp)

    def _probe_both_sides(self) -> None:
        """Is perftest there, and which devices are?"""
        self._ask_sides("/api/rdma/perftest/installed", self._on_installed_resp)
        self._refresh_device_payloads()

    def _on_installed_resp(self, side: str, data: Optional[dict], err: str) -> None:
        if self._closed:
            return
        error = answer_error(data, err)
        if error:
            # No retry: that is not the case of a package that is on its way.
            self._set_status_error(
                f"Could not ask the {side} TG for perftest: {error}")
            return
        installed = bool(data.get("installed"))
        if not installed:
            self._set_status_error(
                f"perftest is NOT installed on {side} TG. "
                "Tools > RDMA > Setup RDMA installs it. "
                "v0.3.18+ servers auto-install in the "
                "background — this banner will clear automatically "
                "within ~2 min if so."
            )
            self._start_btn.setEnabled(False)
            self._perftest_missing_sides.add(side)
            self._maybe_start_perftest_retry()
            return
        # Success path. If we were retrying because this side was
        # previously missing, that's now resolved.
        self._perftest_missing_sides.discard(side)
        if not self._perftest_missing_sides and self._perftest_retry_timer is not None:
            self._stop_perftest_retry()
            self._status_label.setText("")
            self._start_btn.setEnabled(not self._running)

    def _maybe_start_perftest_retry(self) -> None:
        """Begin re-probing /api/rdma/perftest/installed every 5 sec
        while at least one TG reports perftest missing. Idempotent:
        if a timer is already running (the OTHER side hit the missing
        case first), this call is a no-op.

        Capped at 24 ticks (2 min) — v0.3.18 server-side auto-install
        completes in ~30 sec; if perftest still isn't there after 2 min
        something else is broken (apt failure, kill-switch, wrong
        distro) and re-probing is no longer informative."""
        if self._perftest_retry_timer is not None:
            return
        self._perftest_retry_attempts = 0
        self._perftest_retry_timer = QTimer(self)
        self._perftest_retry_timer.timeout.connect(self._perftest_retry_tick)
        self._perftest_retry_timer.start(5000)  # 5 sec

    def _perftest_retry_tick(self) -> None:
        """One retry beat. Re-probes both sides via the existing
        _probe_both_sides() flow — _on_installed_resp handles success
        (clear banner + stop timer) and continued failure (timer
        keeps firing). Hits the 2-min cap → give up gracefully."""
        self._perftest_retry_attempts += 1
        if self._perftest_retry_attempts > 24:  # 24 * 5s = 2 min
            self._stop_perftest_retry()
            # Leave the existing red banner as-is — operator now
            # knows auto-install didn't land within the expected
            # window and should investigate
            # /var/log/netgen-auto-install.log on the server.
            return
        self._probe_both_sides()

    def _stop_perftest_retry(self) -> None:
        """Safe to call when the timer was never started."""
        if self._perftest_retry_timer is not None:
            self._perftest_retry_timer.stop()
            self._perftest_retry_timer = None

    def _end(self) -> None:
        self._stop_perftest_retry()
        super()._end()

    def _on_devices_resp(self, side: str, data: Optional[dict], err: str) -> None:
        sides = ["server", "client"] if self._server_tg_url == self._client_tg_url else [side]
        error = answer_error(data, err)
        devices = [] if error else data.get("devices") or []
        for side in sides:
            combo = self._on_side(side)[2]
            chosen = combo.currentData()
            if error and chosen:
                continue        # the list from before is better than none
            self._device_payloads[side] = {
                (d.get("name") or "?"): d for d in devices
            }
            combo.blockSignals(True)
            combo.clear()
            for dev in devices:
                name = dev.get("name") or "?"
                # First port's link_layer + rate, to tell RoCEv2 from native
                # IB, and the netdev name(s) to find the card in `ip link`.
                first = (dev.get("ports") or [{}])[0]
                net_ifaces = dev.get("net_ifaces") or []
                iface_tag = f", iface={'+'.join(net_ifaces)}" if net_ifaces else ""
                combo.addItem(
                    f"{name}  [{first.get('link_layer', '?')}, {first.get('rate', '?')}, "
                    f"port1={first.get('state', '?')}{iface_tag}]", userData=name)
            if error:
                combo.addItem(f"(no answer: {error})", userData=None)
            elif not devices:
                combo.addItem("(no RDMA devices)", userData=None)
            # The list is read again at every Start: keep what was chosen.
            combo.setCurrentIndex(max(0, combo.findData(chosen)))
            combo.blockSignals(False)
            if combo.currentData() != chosen:
                self._on_card_changed(side)

    # ─────────── GIDs

    def _on_card_changed(self, side: str) -> None:
        self._gid_combos[side].setCurrentIndex(0)       # automatic
        self._ask_gids(side)

    def _ask_gids(self, side: str) -> None:
        card = self._card(side)
        self._show_gids(side)
        if not card[1]:
            return

        def answered(data, err):
            error = answer_error(data, err)
            self._probes[card] = {"error": error} if error else data
            if not self._closed and self._card(side) == card:
                self._show_gids(side)
        _get_async(self, probe_url(card), answered)

    def _show_gids(self, side: str) -> None:
        """Fill the list of a side, and keep what was chosen."""
        combo, card = self._gid_combos[side], self._card(side)
        chosen = combo.currentData()
        rows = [r for r in gid_rows((self._probes.get(card) or {}).get("gids"))
                if r[0] is not None]
        combo.clear()
        combo.addItem(f"automatic: {self._gid_name(card, self._auto_gid(side))}", None)
        for row in rows:
            combo.addItem(gid_text(row), row[0])
        if not rows:            # this server does not list them
            for index in range(16):
                combo.addItem(str(index), index)
        if chosen is not None and combo.findData(chosen) < 0:
            combo.addItem(str(chosen), chosen)
        combo.setCurrentIndex(0 if chosen is None else combo.findData(chosen))

    def _auto_gid(self, side: str) -> int:
        other = "client" if side == "server" else "server"
        return self._gid_index_for(self._card(side), self._card(other))

    # ─────────── start / stop

    def _common_opts(self) -> Dict[str, Any]:
        """Compose the test params that go on BOTH sides verbatim."""
        opts = {
            "msg_size": int(self._msg_size_spin.value()),
            "qp_count": int(self._qp_count_spin.value()),
            "duration": int(self._duration_spin.value()),
            "mtu": int(self._mtu_combo.currentData() or _DEFAULT_MTU_CODE),
            "tx_depth": int(self._tx_depth_spin.value()),
            "bidirectional": bool(self._bidir_check.isChecked()),
            "cpu_util": bool(self._cpu_util_check.isChecked()),
            "report_gbits": True,
        }
        # v0.5.177: latency-vs-size sweep. Backend ignores msg_size +
        # duration when sweep_sizes=True, but we send them anyway so
        # the legacy parser still has a fallback if the operator
        # toggles back to a normal run mid-job.
        if (self._sweep_sizes_check.isChecked()
                and self._sweep_sizes_check.isVisibleTo(self)):
            opts["sweep_sizes"] = True
            opts["iterations_per_size"] = int(
                self._sweep_iters_spin.value())
        return opts

    def _on_sweep_toggled(self, checked: bool) -> None:
        """v0.5.177: when the sweep checkbox flips on, grey out the
        Message size + Duration fields (perftest -a ignores both)
        and enable the per-size iterations spinbox so it's clear
        what governs the run."""
        self._sweep_iters_spin.setEnabled(checked)
        self._msg_size_spin.setEnabled(not checked)
        self._duration_spin.setEnabled(not checked)

    def _refresh_sweep_visibility(self) -> None:
        """Hide the sweep group entirely when a *_bw test is picked
        (sweep on BW just makes a 12-minute run with no extra signal
        vs single-size). For *_lat tests the group is the whole
        reason this feature exists.

        v0.5.181 B-1: preserve the operator's sweep preference when
        Run-all is auto-cycling the test type. Pre-fix, the queue
        pumping the combo from `read_bw` → `send_lat` would untick
        sweep on every BW hop, losing the operator's intent for the
        lat tests later in the queue. Only auto-untick on operator-
        initiated combo change (run-all inactive)."""
        is_lat = (self._test_combo.currentData() or "").endswith("_lat")
        for w in (self._sweep_sizes_check, self._sweep_iters_spin):
            w.setVisible(is_lat)
        run_all_active = (
            bool(getattr(self, "_remaining_tests", None))
            or not self._run_all_check.isEnabled())
        if (not is_lat
                and self._sweep_sizes_check.isChecked()
                and not run_all_active):
            # Un-tick so the next *_lat selection starts fresh.
            self._sweep_sizes_check.setChecked(False)

    # ───────── Live stats

    def _scroll_stats_to_bottom(self) -> None:
        """Keep the last line in view."""
        cur = self._stats_view.textCursor()
        cur.movePosition(QTextCursor.End)
        self._stats_view.setTextCursor(cur)
        # Later: now the last wrapped line has no place yet. And not
        # ensureCursorVisible itself: when the window is closed before the
        # timer fires, Qt still calls it, and that ends the client.
        QTimer.singleShot(0, self._show_stats_end)

    def _show_stats_end(self) -> None:
        self._stats_view.ensureCursorVisible()

    def _show_progress(self) -> None:
        super()._show_progress()
        self._stats_view.count(f"{self._progress_label.text()}  "
                               "(perftest reports its values at the end)")

    def _stop_poll(self) -> None:
        super()._stop_poll()
        self._stats_view.end_count()

    # ───────── pre-flight check

    def _on_preflight_clicked(self) -> None:
        """Open the RDMA pre-flight dialog. Probes both endpoints,
        surfaces port state / IPs / GIDs / same-subnet trap,
        offers temporary test IPs."""
        endpoints = [(side.capitalize(), *self._card(side)) for side in ("server", "client")]
        if not all(device for _, _, device, _ in endpoints):
            QMessageBox.information(
                self, "Pre-flight check",
                "Pick a device on both sides first (combos are "
                "still probing).",
            )
            return
        self._run_preflight(endpoints, [
            self._gid_combos[side].currentData() for side in ("server", "client")],
            [(self._card("server"), self._card("client"))])

    def _use_test_addresses(self) -> None:
        for side, combo in self._gid_combos.items():
            if self._test_address(self._card(side)):
                combo.setCurrentIndex(0)        # automatic
            self._ask_gids(side)

    # ───────── the check at Start

    def _on_start_clicked(self) -> None:
        server, client = self._card("server"), self._card("client")
        if not server[1]:
            self._set_status_error("Pick a server-side RDMA device.")
            return
        if not client[1]:
            self._set_status_error("Pick a client-side RDMA device.")
            return
        if not self._check_sibling_conflict("server", *server[:2]):
            return
        if not self._check_sibling_conflict("client", *client[:2]):
            return
        self._begin()
        self._run_cards = {"server": server, "client": client}
        self._maybe_populate_run_all_queue()
        self._check_cards([(server, client)])

    def _take_gids(self) -> None:
        for side, combo in self._gid_combos.items():
            self._show_gids(side)
            index = combo.currentData()
            self._run_gids[side] = self._auto_gid(side) if index is None else index

    def _start_test(self) -> None:
        """One test with the settings of the fields, on the cards of this run."""
        self._refresh_device_payloads()
        self._run_opts = self._common_opts()
        gids = self._run_gids
        sweep = bool(self._run_opts.get("sweep_sizes"))
        self._stats_view.log(f"[{self._test_combo.currentData()}] " + " → ".join(
            f"{card[1]} GID {self._gid_name(card, gids[side])}"
            for side, card in reversed(list(self._run_cards.items()))))
        self._begin_test({
            "test": self._test_combo.currentText(),
            "test_id": self._test_combo.currentData(),
            "msg_size": self._run_opts["msg_size"],
            "qp_count": self._run_opts["qp_count"],
            "duration_s": self._run_opts["duration"],
            "tx_depth": self._run_opts["tx_depth"],
            "gid_index": (gids["server"] if gids["server"] == gids["client"] else
                          f"server {gids['server']}, client {gids['client']}"),
            "mtu": self._mtu_combo.currentText(),
            "bidirectional": self._run_opts["bidirectional"],
            "cpu_util": self._run_opts["cpu_util"],
            "parallel_workers": int(self._parallel_workers_spin.value()),
            "iterations": int(self._iterations_spin.value()),
            "sweep_sizes": sweep,
            "iterations_per_size": self._run_opts.get("iterations_per_size"),
        })

    def _run_one_iteration(self) -> None:
        self._set_status_neutral("Starting perftest on both ends…")
        super()._run_one_iteration()

    def _make_workers(self) -> List[Worker]:
        """The first worker runs on any CPU, each other one on its own."""
        params = self._iteration_params
        count = params["parallel_workers"]
        if count > 1:
            cpus, numa_pin, said = self._worker_cpus(count, *self._run_cards["server"][:2])
            if self._iteration_idx == 0:
                self._stats_view.log(f"[workers] starting {said}")
        handshake_id = str(uuid.uuid4())
        workers = []
        for index in range(count):
            common = {
                "test": params["test_id"],
                "handshake_id": handshake_id,
                "note": f"Blast RDMA Flow / {params['test_id']}",
                **self._run_opts,
            }
            if index:
                common.update(
                    handshake_id=f"{handshake_id}-w{index}",
                    note=f"{common['note']} / worker {index}",
                    cpu_pin=cpus[index], numa_pin=numa_pin)
            workers.append(Worker(0, index, *(
                Half(url, {"role": side, "device": device, "ib_port": port,
                           "gid_index": self._run_gids[side], **common})
                for side, (url, device, port) in self._run_cards.items())))
        return workers

    def _peer_addr(self, server: Half, data: Dict[str, Any]) -> str:
        return data.get("listen_addr") or super()._peer_addr(server, data)

    def _show_worker(self, worker: Worker, side: str = "") -> None:
        """A line in Live stats for a worker that runs, or a half that ended."""
        name = f"worker {worker.index}/" if len(self._workers) > 1 else ""
        if worker.problem:
            self._stats_view.log(f"[{name}{side}] did not start: {worker.problem}")
        elif not side:
            self._set_status_neutral("Running.")
            jobs = ", ".join(f"{s} job {h.job_id[:8]}" for s, h in worker.halves.items())
            self._stats_view.log(f"[{name}both] running, {jobs}")
        elif side in worker.ended_by_us and worker.halves[side].ended:
            self._stats_view.log(f"[{name}{side}] stopped, as the other end was gone")
        elif worker.halves[side].ended:
            self._render_job_into_stats(f"{name}{side}", worker.halves[side].job)

    def _part_rows(self) -> List[Dict[str, Any]]:
        rows = [{"label": f"worker {w.index}", **w.row()} for w in self._workers]
        if self._iterations_total > 1:
            done = {"label": f"iter #{self._iteration_idx + 1}", **add_up(rows)}
            self._stats_view.log(f"[iteration {self._iteration_idx + 1}/"
                                 f"{self._iterations_total}] {_values(done)}")
        return rows

    def _entry_rows(self) -> List[Dict[str, Any]]:
        if self._iterations_total == 1:
            return super()._entry_rows()
        return [{**add_up(rows), "label": f"iter #{n}"}
                for n, rows in enumerate(self._iterations, 1)]

    def _entry_details(self) -> Dict[str, Any]:
        details = []
        for side, card in self._run_cards.items():
            _url, hca, port = card
            details.append({
                "side": side, "tg": self._on_side(side)[1], "hca": hca, "ib_port": port,
                "gid": self._gid_name(card, self._run_gids[side]),
                "device": self._device_payloads[side].get(hca)})
        return {
            "kind": "blast",
            "endpoints": {d["side"]: f"{d['tg']} {d['hca']}" for d in details},
            "endpoint_details": details,
        }

    def cards_in_use(self) -> set:
        """(server, device) of the test that runs now."""
        return {card[:2] for card in self._run_cards.values()} if self._running else set()

    def _render_job_into_stats(self, name: str, job: dict) -> None:
        """The line of a perftest process that has ended."""
        rc = job.get("returncode")
        text = f"[{name}] done (rc={rc})" if rc is not None else f"[{name}] ended"
        values = _values({key: job.get(field) for key, field in VALUES.items()})
        if values:
            size = job.get("final_msg_size_bytes")
            text += (f"  size={size}B" if size is not None else "") + f"  {values}"
        if job.get("error"):
            text += f"\n  err={job['error']}"
        self._stats_view.log(text)

    # ───────── v0.5.155 Parallel workers + 🚀 Max BW

    def _on_max_bw_clicked(self) -> None:
        """Query /api/rdma/host_info on the server-side TG and
        auto-pick the optimal worker count via
        `pick_workers_for_hca`. Sets the spinbox; doesn't fire
        Start (operator confirms via the Start button)."""
        hca = self._server_device_combo.currentData()
        if not hca:
            self._set_status_error(
                "Pick a server-side device first.")
            return
        self._set_status_neutral("Querying host topology…")

        def _on_info(data, err):
            error = answer_error(data, err)
            if error:
                self._set_status_error(
                    f"Could not read the CPUs of the server: {error}. Set "
                    f"Parallel workers manually.")
                return
            self._host_info_cache[self._server_tg_url] = data
            try:
                from utils.rdma_host_info import pick_workers_for_hca
                pick = pick_workers_for_hca(
                    hca=hca, requested=None, info=data)
            except Exception as exc:
                self._set_status_error(
                    f"pick_workers failed: {exc}")
                return
            wc = int(pick.get("worker_count") or 1)
            # Cap to the spinbox max.
            wc = max(1, min(wc, 64))
            self._parallel_workers_spin.setValue(wc)
            # v0.5.181 followup: surface what Max BW actually
            # picked so operators can compare against the linear
            # fallback. On single-socket hosts the NUMA-aware
            # picks often match the linear range — operator's
            # observation that "no difference" was correct on
            # srv06 specifically. Show the cpus + numa so the
            # equivalence is visible, not invisible.
            cpus = pick.get("cpus") or []
            numa = pick.get("numa_pin")
            cpu_summary = format_cpus(cpus)
            self._stats_view.log(
                f"[max-bw] picked workers={wc} "
                f"cpus={cpu_summary} numa={numa}\n"
                f"  reason: {pick.get('reason', '?')}")
            self._set_status_ok(
                f"🚀 {wc} worker(s) · "
                f"cpus={cpu_summary} numa={numa}")

        _get_async(
            self,
            f"{self._server_tg_url}/api/rdma/host_info",
            _on_info, timeout=4.0,
        )

    # ───────── v0.5.151 QP-verify help

    def _show_qp_verify_help(self) -> None:
        """Pop a help panel with concrete `rdma resource show qp`
        commands the operator can run to verify that perftest is
        actually using qp_count QPs.

        Pre-fills commands with the currently-selected (host, HCA,
        IB port, qp_count). Falls back to `<hca>` / `<server>`
        placeholders when nothing is picked yet — the panel is
        still informative as a reference doc.
        """
        from urllib.parse import urlparse

        def _host(url: str) -> str:
            try:
                return urlparse(url).hostname or url
            except Exception:
                return url

        srv_host = _host(self._server_tg_url)
        cli_host = _host(self._client_tg_url)
        srv_dev = self._server_device_combo.currentData() or "<server-hca>"
        cli_dev = self._client_device_combo.currentData() or "<client-hca>"
        srv_port = int(self._server_port_spin.value())
        cli_port = int(self._client_port_spin.value())
        qp_n = int(self._qp_count_spin.value())
        same_host = srv_host == cli_host

        dlg = _QpVerifyHelpDialog(
            srv_host=srv_host, cli_host=cli_host,
            srv_dev=srv_dev, cli_dev=cli_dev,
            srv_port=srv_port, cli_port=cli_port,
            qp_n=qp_n, same_host=same_host,
            parent=self,
        )
        dlg.exec_()

    def _pick_other_hca_for_client(self) -> None:
        """v0.5.149: same-host two-HCA shortcut. Picks the device
        AFTER the server-side selection on the client combo. Wraps
        to index 0 if the server picked the last device.

        Skips placeholder entries (userData=None) so the operator
        doesn't accidentally end up with `(probing…)` or
        `(no HCAs)` selected.

        If the client combo only has one real entry, no-op — the
        same-host two-HCA test is impossible with a single HCA;
        the operator would just see same-HCA loopback.
        """
        srv_dev = self._server_device_combo.currentData()
        if not srv_dev:
            return
        # Find the server's index on the client combo.
        srv_idx = self._client_device_combo.findData(srv_dev)
        if srv_idx < 0:
            # Server-side device not present on client (race or
            # asymmetric probe response). Fall back to mirror — at
            # least the operator gets a valid same-HCA loopback.
            self._mirror_server_to_client()
            return
        # Count real devices (skipping placeholders).
        real_indices = [
            i for i in range(self._client_device_combo.count())
            if self._client_device_combo.itemData(i) is not None
        ]
        if len(real_indices) < 2:
            # Only one real HCA — two-HCA test is meaningless.
            return
        # Pick the next real device after srv_idx (wrap).
        pos_in_reals = real_indices.index(srv_idx) if srv_idx in real_indices else 0
        target = real_indices[(pos_in_reals + 1) % len(real_indices)]
        self._client_device_combo.setCurrentIndex(target)
        # IB port: keep client port at its current value. Sibling
        # ports of a dual-port NIC are exposed as separate HCAs
        # with their own ib_port=1 — the spinbox stays at 1.

    def _mirror_server_to_client(self) -> None:
        """v0.5.147 Loopback button: copy the server-side device
        selection + IB port onto the client side. The canonical
        RDMA smoke test runs both perftest processes against the
        same HCA — verbs bounces internally, no fabric required.

        If the server combo hasn't probed yet (`(probing…)` /
        userData is None), no-op silently — the user can click
        again once devices show up.
        """
        srv_dev = self._server_device_combo.currentData()
        if not srv_dev:
            return
        idx = self._client_device_combo.findData(srv_dev)
        if idx < 0:
            # Client side hasn't received this device yet (still
            # probing). Add a placeholder so we don't drop the
            # selection — _on_devices_resp will pick the right
            # index on its next pass.
            self._client_device_combo.addItem(srv_dev, userData=srv_dev)
            idx = self._client_device_combo.findData(srv_dev)
        self._client_device_combo.setCurrentIndex(idx)
        self._client_port_spin.setValue(self._server_port_spin.value())

    def _check_sibling_conflict(self, side: str, tg_url: str, device: str) -> bool:
        """Return True if OK to proceed; False if operator cancelled."""
        sibs = self._sibling_iface_provider() or set()
        if (tg_url, device) in sibs:
            ans = QMessageBox.warning(
                self, "Sibling Blast RDMA Flow",
                f"Another Blast RDMA Flow dialog is already targeting "
                f"<b>{device}</b> on {side} TG.\n\n"
                "Two perftest runs on the same HCA usually work but can "
                "share queue resources and skew each other's BW report. "
                "Proceed?",
                QMessageBox.Yes | QMessageBox.Cancel,
                QMessageBox.Cancel,
            )
            return ans == QMessageBox.Yes
        return True


def _values(row: Dict[str, Any]) -> str:
    """The values of a row of the report as text."""
    if is_number(row.get("lat_avg_us")):
        parts = [(name, row.get(f"lat_{name}_us"), "µs") for name in ("avg", "min", "max", "p99")]
        text = "lat " + "  ".join(f"{n}={v:g}{u}" for n, v, u in parts if is_number(v))
    elif is_number(row.get("bw_gbps")):
        text = f"BW avg={row['bw_gbps']:g} Gbps"
        if is_number(row.get("msgrate_mpps")):
            text += f"  MsgRate={row['msgrate_mpps']:g} Mpps"
    else:
        return row.get("error") or ""
    return text + (f"  ({row['error']})" if row.get("error") else "")


class _QpVerifyHelpDialog(Tinted):
    """Modal showing how to verify perftest is using the operator's
    requested QP count. Substitutes the current dialog state
    (host, HCA, IB port, qp_count) into the command templates so
    copy-paste is one click.

    Pure reference doc — no async calls, no side effects. Closes
    the SSH-vs-curl gap left by v0.5.150: operators have a
    button-driven test runner AND a button-driven verification
    path.
    """

    def __init__(
        self,
        *,
        srv_host: str, cli_host: str,
        srv_dev: str, cli_dev: str,
        srv_port: int, cli_port: int,
        qp_n: int, same_host: bool,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Verify Active QPs")
        self.setMinimumSize(720, 580)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        intro = hint(
            "<span style='font-size:13px; font-weight:600;'>"
            "Verify Active QPs</span>"
            "&nbsp;&nbsp;"
            f"qp_count = <b>{qp_n}</b>. perftest doesn't print its "
            "QP table by default — these commands let you see it "
            "from the outside while the test is running."
        )
        intro.setWordWrap(True)
        root.addWidget(intro)

        # Cache the SSH/raw command pairs so the buttons can copy
        # exactly what's rendered.
        self._cmd_pairs: list = []

        def _add_section(
            title: str, blurb: str, commands: list
        ) -> None:
            box = QGroupBox(title)
            v = QVBoxLayout(box)
            v.setContentsMargins(8, 4, 8, 6)
            v.setSpacing(4)
            blurb_lbl = hint(blurb)
            blurb_lbl.setWordWrap(True)
            v.addWidget(blurb_lbl)
            for cmd in commands:
                row = QHBoxLayout()
                row.setSpacing(6)
                edit = QLineEdit(cmd)
                edit.setReadOnly(True)
                edit.setFont(QFont("Menlo"))
                edit.setStyleSheet(
                    "background:palette(alternate-base); border:1px solid palette(mid); "
                    "padding:4px; border-radius:3px;"
                )
                row.addWidget(edit, 1)
                btn = QPushButton("Copy")
                btn.setFixedWidth(54)
                btn.clicked.connect(
                    lambda _=False, e=edit: self._copy_to_clipboard(e.text()))
                row.addWidget(btn)
                v.addLayout(row)
                self._cmd_pairs.append(cmd)
            root.addWidget(box)

        # Build the ssh-wrapped form for each command. If the
        # operator is on the same host (rare but possible), still
        # show ssh — they can drop the prefix mentally.
        def _ssh(host: str, cmd: str) -> str:
            return f"ssh {host} '{cmd}'"

        # ── Section 1: count.
        _add_section(
            "1. Count active QPs",
            (
                f"Should be ≈ <b>{qp_n}</b> on each side (perftest "
                f"adds 1 control QP during setup). Run WHILE the "
                f"test is running."
            ),
            [
                _ssh(srv_host,
                     f"rdma resource show qp link {srv_dev}/{srv_port} | wc -l"),
            ] + ([
                _ssh(cli_host,
                     f"rdma resource show qp link {cli_dev}/{cli_port} | wc -l"),
            ] if not same_host or srv_dev != cli_dev else []),
        )

        # ── Section 2: detail.
        _add_section(
            "2. QP detail (state, PD, owning process)",
            (
                "Each row is one QP. Look for <code>state RTS</code> "
                "(Ready To Send) on every QP — anything stuck in "
                "<code>INIT</code> or <code>RTR</code> is failing "
                "to transition. <code>pid</code> should be perftest."
            ),
            [
                _ssh(srv_host,
                     f"rdma resource show qp link {srv_dev}/{srv_port} -d"),
            ] + ([
                _ssh(cli_host,
                     f"rdma resource show qp link {cli_dev}/{cli_port} -d"),
            ] if not same_host or srv_dev != cli_dev else []),
        )

        # ── Section 3: JSON (machine-parseable).
        _add_section(
            "3. JSON (for scripts)",
            (
                "Same info as section 2 but JSON. Useful when "
                "scripting verification or piping into <code>jq</code>."
            ),
            [
                _ssh(srv_host,
                     f"rdma resource show qp link {srv_dev}/{srv_port} -jp"),
            ],
        )

        # ── Section 4: perftest verbose.
        _add_section(
            "4. perftest verbose mode (-v)",
            (
                "Alternative: re-run with <code>-v</code> and "
                "perftest itself will print every QP's QPN as it "
                "creates them. Pass via the API escape hatch:"
            ),
            [
                (
                    f"curl -X POST http://{srv_host}:5050"
                    f"/api/rdma/perftest/start "
                    f"-H 'Content-Type: application/json' "
                    f"-d '{{\"role\":\"server\",\"device\":\"{srv_dev}\","
                    f"\"test\":\"send_bw\",\"qp_count\":{qp_n},"
                    f"\"perf_extra\":[\"-v\"]}}'"
                ),
                (
                    f"# Then fetch stdout_tail from the job "
                    f"endpoint:\n"
                    f"curl http://{srv_host}:5050/api/rdma/perftest/job/<job_id>"
                ),
            ],
        )

        # ── Section 5: cross-check via PHY counters.
        _add_section(
            "5. Wire-level cross-check (ethtool PHY counters)",
            (
                "Independent confirmation that the QPs are doing "
                "work. Sample twice, 5s apart; delta / 5 = pps. "
                "Should match the perftest result row's MsgRate."
            ),
            [
                _ssh(srv_host,
                     f"ethtool -S $(ls /sys/class/infiniband/{srv_dev}"
                     f"/device/net | head -1) "
                     f"| grep -E 'tx_packets_phy|tx_bytes_phy'"),
            ],
        )

        # Footer: "copy all" + close.
        btn_row = QHBoxLayout()
        copy_all = QPushButton("Copy all commands")
        copy_all.setToolTip(
            "Copy every command above to the clipboard, one per "
            "line. Useful for pasting into a single SSH session."
        )
        copy_all.clicked.connect(lambda: self._copy_to_clipboard(
            "\n".join(self._cmd_pairs)))
        btn_row.addWidget(copy_all)
        btn_row.addStretch(1)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)
        root.addLayout(btn_row)

    @staticmethod
    def _copy_to_clipboard(text: str) -> None:
        try:
            from PyQt5.QtWidgets import QApplication
            cb = QApplication.clipboard()
            if cb is not None:
                cb.setText(text)
        except Exception:
            pass


# ─────────────────────────────────── v0.5.152 same-subnet trap confirm ──


class _StartBlockerConfirmDialog(Tinted):
    """v0.5.153: generalized from v0.5.152's
    `_SameSubnetTrapConfirmDialog`. Pops on Start when the auto-
    probe detects any of these blockers:

      * `probe_failed` — one of the probes errored (timeout, server
        down, etc). Only Cancel / Continue offered (no auto-fix).
      * `down_port`    — at least one port is not ACTIVE. Only
        Cancel / Continue (auto-fix can't bring a link up).
      * `no_card`      — a mistyped card, or one without a network
        interface. Only Cancel / Continue.
      * `missing_ip`   — at least one iface has no IP address. Apply
        auto-configures test IPs (auto-fixable).
      * `same_subnet`  — same-subnet routing trap. Apply auto-
        reconfigures with non-conflicting CIDRs (auto-fixable).

    Operator's choice via `choice()` after `exec_()`: one of
    "apply" / "continue" / "cancel". `apply` is only offered for
    auto-fixable reasons.
    """

    _TITLES = {
        "probe_failed": "Endpoint probe failed",
        "down_port":    "Port is not ACTIVE",
        "no_card":      "Card can't be used",
        "missing_ip":   "Missing IP address",
        "same_subnet":  "Same-subnet routing trap",
    }

    _AUTOFIXABLE = {"missing_ip", "same_subnet"}

    def __init__(
        self,
        *,
        reason: str,
        detail: str,
        srv_iface: str,
        cli_iface: str,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle(self._TITLES.get(reason, "Start blocker"))
        self.setMinimumWidth(560)
        self._choice = "cancel"
        self._reason = reason

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        title = QLabel()
        title.setStyleSheet("font-size: 13px; font-weight: 600;")
        tint(title, "warn", f"⚠️  {self._TITLES.get(reason, 'Start blocker')}")
        root.addWidget(title)

        body_text = self._body_for(
            reason, detail, srv_iface, cli_iface)
        body = QLabel(body_text)
        body.setWordWrap(True)
        body.setTextFormat(Qt.RichText)
        root.addWidget(body)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self._on_cancel)
        btn_row.addWidget(cancel_btn)

        btn_row.addStretch(1)

        continue_btn = QPushButton("Continue anyway")
        continue_btn.setToolTip(
            "Skip the auto-fix and run perftest as configured. "
            "It will almost certainly fail at QP→RTR, but useful "
            "if you have an out-of-band fix or want to capture "
            "the failure for debugging."
        )
        continue_btn.clicked.connect(self._on_continue)
        btn_row.addWidget(continue_btn)

        if reason in self._AUTOFIXABLE:
            apply_btn = QPushButton("Apply && Start")
            apply_btn.setDefault(True)
            apply_btn.setStyleSheet(
                "QPushButton { background-color: #0ea5e9; "
                "color: white; padding: 4px 12px; "
                "border-radius: 3px; font-weight: 600; }"
            )
            apply_btn.clicked.connect(self._on_apply)
            btn_row.addWidget(apply_btn)
        else:
            # Non-fixable — surface an Open Pre-flight affordance
            # so the operator can investigate manually. (We don't
            # auto-open it from here — keep the choice in the
            # operator's hands.)
            open_btn = QPushButton("Open Pre-flight…")
            open_btn.setToolTip(
                "Close this dialog and inspect the probe details "
                "(port state, GIDs, IPs) via the Pre-flight panel."
            )
            open_btn.clicked.connect(self._on_open_preflight)
            btn_row.addWidget(open_btn)

        root.addLayout(btn_row)

    @staticmethod
    def _body_for(
        reason: str, detail: str,
        srv_iface: str, cli_iface: str,
    ) -> str:
        if reason == "probe_failed":
            return (
                f"<p>One of the endpoint probes failed:</p>"
                f"<pre>{detail}</pre>"
                f"<p>perftest needs a working probe response to "
                f"validate the setup. Common causes: TG server "
                f"down, network flake, RDMA stack not installed. "
                f"Open Pre-flight to inspect both endpoints, or "
                f"Continue anyway to fire perftest blind.</p>"
            )
        if reason == "down_port":
            return (
                f"<p>{detail}.</p>"
                f"<p>perftest can't bring a QP to RTR through a "
                f"port without link carrier. This isn't auto-"
                f"fixable from netgen — bring the link up "
                f"(<code>ip link set &lt;iface&gt; up</code>, "
                f"check cable / SFP / switch port) and try "
                f"again.</p>"
            )
        if reason == "no_card":
            return (
                f"<p>{escape(detail)}.</p>"
                f"<p>Check the name of the card. Tools → RDMA → RDMA "
                f"Devices shows the cards of a server and their "
                f"interfaces.</p>"
            )
        if reason == "missing_ip":
            return (
                f"<p>{detail}.</p>"
                f"<p>The GIDs of a RoCE card are made from the IP "
                f"addresses of its interface. An IPv4 or an IPv6 "
                f"address will do. With only a link-local one "
                f"(fe80::…) the test may still work: <b>Continue "
                f"anyway</b> tries it.</p>"
                f"<p><b>Apply &amp; Start</b> gives both cards a "
                f"temporary IPv4 address and starts the test over "
                f"them. They are removed when this window is "
                f"closed.</p>"
            )
        if reason == "same_subnet":
            return (
                f"<p>Both kernel ifaces share IPv4 subnet "
                f"<code>{detail}</code>:</p>"
                f"<ul>"
                f"<li><code>{srv_iface}</code> (server)</li>"
                f"<li><code>{cli_iface}</code> (client)</li>"
                f"</ul>"
                f"<p>Linux routes traffic between them via "
                f"<code>lo</code> instead of out the wire → "
                f"perftest's QP can't reach RTR.</p>"
                f"<p><b>Apply &amp; Start</b> gives each card a "
                f"temporary address in a subnet of its own that the "
                f"server does not use yet, and starts the test over "
                f"them. They are removed when this window is "
                f"closed.</p>"
            )
        return f"<p>{detail}</p>"

    def _on_apply(self) -> None:
        self._choice = "apply"
        self.accept()

    def _on_continue(self) -> None:
        self._choice = "continue"
        self.accept()

    def _on_cancel(self) -> None:
        self._choice = "cancel"
        self.reject()

    def _on_open_preflight(self) -> None:
        """For non-auto-fixable reasons. Caller can detect this
        via `choice() == 'open_preflight'` and route the operator
        into the Pre-flight dialog."""
        self._choice = "open_preflight"
        self.accept()

    def choice(self) -> str:
        return self._choice
