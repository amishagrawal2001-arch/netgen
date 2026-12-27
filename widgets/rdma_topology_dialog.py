"""widgets/rdma_topology_dialog.py — v0.4.0 RDMA Topology Test dialog.

The N×M companion to RdmaBlastFlowDialog. Closes the largest
functional gap vs. Ixia/Spirent for RDMA testing in a software-only
setup (see Help → Install Guide §10d for the comparison).

Operator workflow:

    1. Tools → RDMA → Topology Test…
    2. Pick a topology shape (single / fan-in / fan-out / mesh / pairwise)
    3. Enter SERVER endpoints (one per line: ``<tg_url> <device>`` [opts])
    4. Enter CLIENT endpoints similarly
    5. Adjust the shared workload params (msg_size, qp_count, …)
    6. Click Start → dialog spawns N×M perftest pairs via existing
       /api/rdma/perftest/start endpoints, aggregates stats in a
       per-pair grid with a TOTAL roll-up row.

Endpoint line format (one per line in the QPlainTextEdit):

    http://host:5050 mlx5_0
    http://host:5050 mlx5_0 port=1 gid=3
    http://host:5050 mlx5_0 port=2 gid=0 label=my-server

Without ``gid`` the RoCE v2 GID of the card's address is used. Starting,
polling, stopping and what is left when the window is closed:
widgets/rdma_run.py.

Lines starting with ``#`` are comments. Blank lines ignored.
"""
from __future__ import annotations

import re
import shlex
import uuid
from dataclasses import replace
from html import escape
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtGui import QFont
from PyQt5.QtWidgets import (
    QButtonGroup, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel,
    QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QRadioButton,
    QSpinBox, QTableWidget, QTableWidgetItem, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

from utils.rdma_report import headline
from utils.rdma_results import add_up, gid_rows, gid_text, has_value, is_number
from utils.rdma_topology import (
    RdmaPairPlan, RdmaTopologyEndpoint, RdmaTopologySpec,
    SHAPE_FAN_IN, SHAPE_FAN_OUT, SHAPE_MESH, SHAPE_PAIRWISE, SHAPE_SINGLE,
    client_start_payload, expand_pairs, server_start_payload, validate_spec,
)
from widgets.scroll_body import scroll_body
from widgets.rdma_blast_flow_dialog import (
    _DEFAULT_DURATION_SECS, _DEFAULT_MSG_SIZE, _DEFAULT_MTU_CODE,
    _DEFAULT_QP_COUNT, _DEFAULT_TX_DEPTH, _MTU_OPTIONS, _TESTS, _get_async,
)
from widgets.rdma_run import (
    GROUP_STYLE, CardPort, Half, RdmaRunWindow, Tinted, Worker, answer_error,
    format_cpus, hint, plain, probe_url, tint, wrap,
)


_SHAPE_LABELS = [
    (SHAPE_SINGLE,   "Single  1↔1"),
    (SHAPE_FAN_IN,   "Fan-in  N→1"),
    (SHAPE_FAN_OUT,  "Fan-out  1→N"),
    (SHAPE_MESH,     "Mesh  N×M"),
    (SHAPE_PAIRWISE, "Pairwise  N↔N"),
]


# ─────────────────────────────────── endpoint-line parser ──────────────


def parse_endpoint_line(line: str) -> Optional[RdmaTopologyEndpoint]:
    """Parse one endpoint line. Returns None for blank/comment lines.
    Raises ValueError on malformed lines (caller catches + surfaces
    in the dialog).

    Grammar (loose):
        <tg_url> <device> [key=value ...]
    Supported keys: port, gid, label.
    """
    s = line.strip()
    if not s or s.startswith("#"):
        return None
    try:
        tokens = shlex.split(s)
    except ValueError as e:
        raise ValueError(f"shell-style parse error: {e}")
    if len(tokens) < 2:
        raise ValueError(
            f"need at least <tg_url> <device>; got {len(tokens)} token(s)"
        )
    tg_url, device = tokens[0].rstrip("/"), tokens[1]
    if not (tg_url.startswith("http://") or tg_url.startswith("https://")):
        raise ValueError(f"tg_url must start with http(s)://; got {tg_url!r}")
    if not device:
        raise ValueError("device cannot be empty")

    port, gid, label, gid_given = 1, 3, None, False
    for kv in tokens[2:]:
        if "=" not in kv:
            raise ValueError(
                f"trailing token {kv!r} not in key=value form"
            )
        k, v = kv.split("=", 1)
        if k == "port":
            try:
                port = int(v)
            except ValueError:
                raise ValueError(f"port must be int; got {v!r}")
        elif k == "gid":
            try:
                gid, gid_given = int(v), True
            except ValueError:
                raise ValueError(f"gid must be int; got {v!r}")
        elif k == "label":
            label = v
        else:
            raise ValueError(
                f"unknown key {k!r} (want one of: port, gid, label)"
            )
    return RdmaTopologyEndpoint(
        tg_url=tg_url, device=device, ib_port=port, gid_index=gid,
        label=label, gid_given=gid_given,
    )


def parse_endpoint_block(text: str) -> Tuple[List[RdmaTopologyEndpoint], List[str]]:
    """Parse a multi-line block. Returns (endpoints, errors).
    Errors are per-line — one entry per malformed line. The dialog
    surfaces them in the status banner so the operator can fix all
    at once."""
    eps: List[RdmaTopologyEndpoint] = []
    errs: List[str] = []
    for i, raw in enumerate(text.splitlines(), start=1):
        try:
            ep = parse_endpoint_line(raw)
        except ValueError as e:
            errs.append(f"line {i}: {e}")
            continue
        if ep is not None:
            eps.append(ep)
    return eps, errs


def _card(ep: RdmaTopologyEndpoint) -> CardPort:
    return ep.tg_url, ep.device, int(ep.ib_port)


# ─────────────────────────────────── the dialog ────────────────────────


class RdmaTopologyDialog(RdmaRunWindow):
    """N×M RDMA test orchestrator. Same workload knobs as the
    single-pair RdmaBlastFlowDialog, but with endpoint groups +
    a topology shape + per-pair stats aggregation."""

    PARTS = "pairs"
    REPORT = ("Topology", "topology", "RDMA Topology Test")

    def __init__(
        self,
        parent=None,
        *,
        known_servers: Optional[List[Tuple[str, str]]] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("RDMA Topology Test")
        self.setMinimumSize(720, 640)
        self._plans: List[RdmaPairPlan] = []
        # (url, label) of the servers in the main window, for the pickers.
        # Empty = no picker button (operator still types lines by hand).
        self._known_servers: List[Tuple[str, str]] = list(known_servers or [])
        # /api/rdma/devices of each server, by HCA name, for the report.
        self._endpoint_device_cache: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._run_opts: Dict[str, Any] = {}
        self._where_workers_run = ""        # the CPUs of parallel workers
        # Where the rows of the running iteration start in the table.
        self._current_iter_base_row: int = 0

        self._build_ui()

    # ────────────────────────── UI construction ───────────────────────

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        # v0.5.160 followup: tighter root margins + spacing so the
        # dialog packs more densely on a 1280×800 laptop screen.
        root.setContentsMargins(8, 6, 8, 6)
        root.setSpacing(4)

        self.setStyleSheet(GROUP_STYLE)

        # v0.5.160 followup: dropped the verbose header banner —
        # the window title already says "RDMA Topology Test", and
        # the Install Guide §10d reference belongs in the Help
        # menu, not stealing a row of vertical real estate.

        # ── Topology shape picker + pair-count preview
        shape_box = QGroupBox("Topology")
        sh = QHBoxLayout(shape_box)
        sh.setContentsMargins(6, 2, 6, 2)
        sh.setSpacing(10)
        self._shape_group = QButtonGroup(self)
        self._shape_buttons: Dict[str, QRadioButton] = {}
        for sid, slabel in _SHAPE_LABELS:
            rb = QRadioButton(slabel)
            self._shape_group.addButton(rb)
            self._shape_buttons[sid] = rb
            rb.toggled.connect(self._refresh_pair_count)
            sh.addWidget(rb)
        # Default: mesh — the most general shape, useful demo
        self._shape_buttons[SHAPE_MESH].setChecked(True)
        # A long message must not make the page wider than the window.
        self._pair_count_label = wrap(QLabel())
        self._pair_count_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self._say_pairs("hint", "0 pairs")
        sh.addWidget(self._pair_count_label, 1)
        root.addWidget(shape_box)

        # ── Endpoint editors — two side-by-side text panes
        # v0.5.160 followup: shorter title; format hint lives in
        # the textarea placeholder where the operator actually
        # needs it.
        endpoints_box = QGroupBox("Endpoints")
        eg = QGridLayout(endpoints_box)
        eg.setContentsMargins(8, 4, 8, 4)
        eg.setHorizontalSpacing(8)
        eg.setVerticalSpacing(3)

        # v0.5.143: Each side gets a header row with a "Pick from
        # servers…" button so the operator doesn't have to type
        # `http://srv01:5050 mlx5_0` by hand. The picker fetches
        # /api/rdma/devices on each known TG and presents checkboxes
        # for every (server, HCA) pair.
        def _make_side_header(title: str, side: str) -> QWidget:
            box = QWidget()
            h = QHBoxLayout(box)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(6)
            h.addWidget(QLabel(f"<b>{title}</b>"))
            h.addStretch(1)
            btn = QPushButton("Pick from servers…")
            btn.setEnabled(bool(self._known_servers))
            if not self._known_servers:
                btn.setToolTip(
                    "No registered TGs visible from this dialog. "
                    "Add servers via the main window's Server Tree, "
                    "then reopen this dialog to use the picker."
                )
            else:
                btn.setToolTip(
                    "Browse RDMA HCAs on every registered TG and "
                    "append selected (server, device) lines to this "
                    "list."
                )
            btn.clicked.connect(lambda _=False, s=side: self._open_endpoint_picker(s))
            h.addWidget(btn)
            return box

        eg.addWidget(_make_side_header("Server endpoints", "server"), 0, 0)
        eg.addWidget(_make_side_header("Client endpoints", "client"), 0, 1)

        # v0.5.147: one-click loopback row (added at the BOTTOM of
        # the endpoints box, below the hint label — see the
        # eg.addWidget(loopback_row, 3, ...) call after the hint).
        # Pick a single (TG, HCA) and have both editors set to the
        # same line. The canonical RDMA smoke test — if this fails,
        # the problem is in the RDMA stack itself (GID / port state
        # / driver) rather than link reachability between two
        # ports.
        self._loopback_btn = QPushButton("↔  Same-host test…")
        self._loopback_btn.setEnabled(bool(self._known_servers))
        self._loopback_btn.setToolTip(
            "Opens a same-host RDMA test picker with two modes:\n\n"
            "• Same-HCA loopback (default) — both sides bind to "
            "the same HCA. perftest's verbs layer bounces packets "
            "internally; no wire, switch, or peer NIC needed. "
            "Use this first when troubleshooting — if it fails, "
            "the issue is in the driver / GID / port state.\n\n"
            "• Two HCAs same host (toggle) — server and client "
            "perftest bind to different RoCE devices on one TG "
            "(e.g. rocep43s0f0 ↔ rocep43s0f1). Exercises the "
            "wire/driver path between sibling devices. Requires a "
            "loopback cable, shared switch, or firmware internal "
            "port-to-port loopback."
        )
        if not self._known_servers:
            self._loopback_btn.setToolTip(
                "Disabled: no registered TGs visible. Add servers "
                "via the main window's Server Tree, then reopen "
                "this dialog."
            )
        self._loopback_btn.clicked.connect(self._open_loopback_picker)

        # v0.5.160 followup: shorter placeholders (the format
        # hint moved into the textarea so it disappears once
        # operator starts typing) + tighter max-height.
        self._server_edit = QPlainTextEdit()
        self._server_edit.setPlaceholderText(
            "http://srv01:5050 mlx5_0  [port=1 gid=3 label=NAME]\n"
            "# blank/# lines ignored"
        )
        self._server_edit.setMaximumHeight(80)
        self._server_edit.textChanged.connect(self._refresh_pair_count)
        mono = QFont("Menlo")
        mono.setStyleHint(QFont.Monospace)
        self._server_edit.setFont(mono)

        self._client_edit = QPlainTextEdit()
        self._client_edit.setPlaceholderText(
            "http://srv04:5050 mlx5_0\n"
            "http://srv05:5050 mlx5_0"
        )
        self._client_edit.setMaximumHeight(80)
        self._client_edit.textChanged.connect(self._refresh_pair_count)
        self._client_edit.setFont(mono)

        eg.addWidget(self._server_edit, 1, 0)
        eg.addWidget(self._client_edit, 1, 1)

        # v0.5.160 followup: dropped the long inline HCA-vs-iface
        # note (now lives in the textarea tooltips below and in
        # Help → Install Guide §10d). The compact footer row
        # carries just the same-host shortcut + a one-line
        # device-clarification hint.
        self._server_edit.setToolTip(
            "device = RDMA HCA name (e.g. mlx5_0) — the InfiniBand "
            "verbs device, NOT an Ethernet interface (ens2f0np0). "
            "perftest addresses the HCA directly via libibverbs."
        )
        self._client_edit.setToolTip(self._server_edit.toolTip())

        footer_row = QWidget()
        _fh = QHBoxLayout(footer_row)
        _fh.setContentsMargins(0, 0, 0, 0)
        _fh.setSpacing(6)
        _fh.addWidget(hint("device = RDMA HCA (mlx5_0), not iface (ens2f0np0)."))
        _fh.addStretch(1)
        _fh.addWidget(self._loopback_btn)
        eg.addWidget(footer_row, 2, 0, 1, 2)

        eg.setColumnStretch(0, 1)
        eg.setColumnStretch(1, 1)
        root.addWidget(endpoints_box)

        # ── Shared workload params — same compact 2-column grid as
        # the single-pair dialog
        test_box = QGroupBox("Workload (per pair)")
        tg = QGridLayout(test_box)
        # v0.5.159: bumped vertical spacing 4 → 8 so spinbox
        # baselines no longer kiss.
        # v0.5.160: operator wanted "more compact" — dial vertical
        # back to 4 (the v0.5.156 baseline) and tighten margins.
        # The Retina-kissing was on Blast's busier layout; Topology
        # has fewer rows so 4 is fine.
        tg.setContentsMargins(8, 4, 8, 4)
        tg.setHorizontalSpacing(8)
        tg.setVerticalSpacing(4)

        self._test_combo = QComboBox()
        for tid, label, _group in _TESTS:
            self._test_combo.addItem(label, userData=tid)
        # v0.5.160 followup: cap so the col 1 stretch doesn't pull
        # the combo across half the dialog. Content is short
        # ("Send — Bandwidth" et al.); 300 px is plenty.
        self._test_combo.setMaximumWidth(300)

        self._mtu_combo = QComboBox()
        for code, label in _MTU_OPTIONS:
            self._mtu_combo.addItem(label, userData=code)
        self._mtu_combo.setCurrentIndex(len(_MTU_OPTIONS) - 1)
        self._mtu_combo.setToolTip(
            "The largest packet of the test (-m). When a port has a smaller "
            "MTU, perftest uses that one, and the result says so."
        )
        self._mtu_combo.setMaximumWidth(300)

        self._msg_size_spin = QSpinBox()
        self._msg_size_spin.setRange(2, 16 * 1024 * 1024)
        self._msg_size_spin.setSingleStep(1024)
        self._msg_size_spin.setValue(_DEFAULT_MSG_SIZE)
        self._msg_size_spin.setSuffix(" B")
        self._msg_size_spin.setFixedWidth(120)

        self._tx_depth_spin = QSpinBox()
        self._tx_depth_spin.setRange(1, 4096)
        self._tx_depth_spin.setValue(_DEFAULT_TX_DEPTH)
        self._tx_depth_spin.setFixedWidth(120)

        self._qp_count_spin = QSpinBox()
        self._qp_count_spin.setRange(1, 131072)
        self._qp_count_spin.setValue(_DEFAULT_QP_COUNT)
        self._qp_count_spin.setFixedWidth(120)

        self._gid_index_spin = QSpinBox()
        self._gid_index_spin.setRange(-1, 255)
        self._gid_index_spin.setSpecialValueText("automatic")
        self._gid_index_spin.setValue(-1)
        self._gid_index_spin.setFixedWidth(120)
        self._gid_index_spin.setToolTip(
            "GID index (perftest -x) of the endpoints without gid=N in their "
            "line. Automatic takes the RoCE v2 entry of the card's IPv4 "
            "address, else of its IPv6 address. Tools > RDMA > RDMA Devices "
            "lists the entries of each card; Pick from servers… offers them "
            "as well."
        )

        self._duration_spin = QSpinBox()
        self._duration_spin.setRange(1, 3600)
        self._duration_spin.setValue(_DEFAULT_DURATION_SECS)
        self._duration_spin.setSuffix(" sec")
        self._duration_spin.setFixedWidth(120)

        self._base_port_spin = QSpinBox()
        self._base_port_spin.setRange(1023, 65000)
        self._base_port_spin.setSpecialValueText("automatic")
        self._base_port_spin.setValue(1023)
        self._base_port_spin.setFixedWidth(120)
        self._base_port_spin.setToolTip(
            "TCP port of the perftest control channel. Automatic: each "
            "server picks a port that is free there. A number is for the "
            "FIRST pair, each other pair gets the next one: for a firewall "
            "that lets only some ports through."
        )

        # v0.5.160 followup: shorter labels — perftest flags live in
        # tooltips. The bare "Bidirectional" / "CPU util" is the
        # operator-facing name.
        self._bidir_check = QCheckBox("Bidirectional")
        self._bidir_check.setToolTip("perftest -b")
        self._cpu_util_check = QCheckBox("CPU util")
        self._cpu_util_check.setToolTip("perftest --cpu_util")

        # v0.5.156 Slice A: Parallel workers — per-pair worker
        # count for true multi-core BW scaling. Each pair spawns
        # K perftest processes per side, each pinned to a
        # different CPU core. With M pairs and K workers each,
        # total perftest processes = 2 × M × K — the picker caps
        # this against NUMA-local core count.
        self._parallel_workers_spin = QSpinBox()
        self._parallel_workers_spin.setRange(1, 64)
        self._parallel_workers_spin.setValue(1)
        self._parallel_workers_spin.setMinimumWidth(80)
        self._parallel_workers_spin.setToolTip(
            "Per-pair worker count. Each pair spawns N perftest "
            "processes on each side, each pinned to a different "
            "CPU core via taskset. For true BW scaling beyond "
            "single-core line rate.\n\n"
            "Total perftest processes = 2 × (pair count) × "
            "(workers). Click 🚀 Max BW to auto-pick a value that "
            "fits the HCA's NUMA-local core count."
        )
        self._max_bw_btn = QPushButton("🚀 Max BW")
        # v0.5.159: was setFixedWidth(82) which clipped "Max BW"
        # on macOS. Use min width so Qt sizes for the platform.
        self._max_bw_btn.setMinimumWidth(108)
        # v0.5.160: cap height so the workers row matches the
        # bare-spinbox row heights.
        self._max_bw_btn.setMaximumHeight(28)
        self._max_bw_btn.setToolTip(
            "Query the first endpoint's host topology, find its "
            "HCA's NUMA-local core count, divide by pair count, "
            "and set Workers = the result. Pinning all workers "
            "to the HCA's home NUMA node aligns CPU + RAM + PCIe."
        )
        self._max_bw_btn.clicked.connect(self._on_max_bw_clicked)

        # v0.5.160: number of full topology-run iterations. Each
        # iteration spawns every pair fresh (new perftest, new
        # handshakes, new ports = base + iter * pair_count) and
        # records one row per pair in the Per-pair stats table,
        # labeled "#<iter>.<pair>". After all iterations finish,
        # a Σ summary row shows avg / min / max BW across them.
        self._iterations_spin = QSpinBox()
        self._iterations_spin.setRange(1, 1000)
        self._iterations_spin.setValue(1)
        self._iterations_spin.setMinimumWidth(80)
        self._iterations_spin.setToolTip(
            "Number of full topology runs. Each iteration re-runs "
            "every pair, recording a new row in the Per-pair stats "
            "table. After all iterations finish, a Σ summary row "
            "shows avg / min / max BW across them.\n\n"
            "Useful for variance characterization (RoCE BW can "
            "swing 5–10% between runs from fabric / NIC PFC "
            "interactions). 5–20 iterations is a sensible range."
        )

        # v0.5.181 M-RE-1: RFC 2544-style sweep checkbox. Same
        # pattern as the Blast dialog v0.5.177 implementation —
        # operators running Topology for fan-out / mesh lat
        # characterization want the per-size curve too. Each
        # pair runs `-a -n N` independently; the report's
        # existing per-pair section gets one chart + table per
        # pair (a 2x2 mesh = 4 rendered curves).
        self._sweep_sizes_check = QCheckBox("Sweep sizes (RFC 2544)")
        self._sweep_sizes_check.setToolTip(
            "Run an RFC 2544-style latency characterization. "
            "Every pair runs perftest -a, which cycles through "
            "every power-of-2 message size from 2 B to 8 MB and "
            "reports min / typ / avg / max / stdev / p99 / p99.9 "
            "at each size.\n\n"
            "When enabled: Message size + Messages are ignored. "
            "iterations-per-size from the spinbox to the right "
            "is used instead. Only available on *_lat tests."
        )
        self._sweep_sizes_check.toggled.connect(self._on_sweep_toggled)
        self._sweep_iters_spin = QSpinBox()
        self._sweep_iters_spin.setRange(100, 100_000)
        self._sweep_iters_spin.setValue(5000)
        self._sweep_iters_spin.setFixedWidth(110)
        self._sweep_iters_spin.setSuffix(" /size")
        self._sweep_iters_spin.setToolTip(
            "Iterations per message size (perftest -n). 5000 is "
            "enough to stabilise t_avg + p99 at small sizes; the "
            "8 MB tail dominates wall-clock. Drop to 1000 for a "
            "quick run; raise to 20000+ for paper-grade jitter "
            "analysis."
        )
        self._sweep_iters_spin.setEnabled(False)

        # v0.5.181 M-RE-1 followup: "Run all tests" cycles through
        # every perftest test type. Same semantics as Blast: each
        # test runs `iterations` times, then queue advances. With
        # 6 tests × iterations = total runs.
        self._run_all_check = QCheckBox("Run all tests")
        self._run_all_check.setToolTip(
            "Cycle through every perftest test type (send_bw, "
            "write_bw, read_bw, send_lat, write_lat, read_lat) "
            "in sequence. Each test runs `iterations` times "
            "across every pair. Total runs = 6 × iterations × "
            "pairs.\n\n"
            "Test combo is disabled while the queue runs; the "
            "combo updates to show the current test for visual "
            "feedback."
        )

        # 2-col grid
        tg.addWidget(QLabel("Test type:"), 0, 0, Qt.AlignRight)
        # v0.5.181 M-RE-1 followup: pack Test type combo + Run-all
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
        tg.addWidget(QLabel("Message size:"), 1, 0, Qt.AlignRight)
        tg.addWidget(self._msg_size_spin,     1, 1)
        tg.addWidget(QLabel("TX depth:"),     1, 2, Qt.AlignRight)
        tg.addWidget(self._tx_depth_spin,     1, 3)
        tg.addWidget(QLabel("QP count:"),  2, 0, Qt.AlignRight)
        tg.addWidget(self._qp_count_spin,  2, 1)
        tg.addWidget(QLabel("GID index:"), 2, 2, Qt.AlignRight)
        tg.addWidget(self._gid_index_spin, 2, 3)
        self._add_length_fields(tg, 3)
        tg.addWidget(QLabel("Base port:"), 3, 2, Qt.AlignRight)
        tg.addWidget(self._base_port_spin, 3, 3)
        # v0.5.156: parallel workers row
        # v0.5.160: Iterations spinbox added alongside Parallel
        # workers — operator wanted N-run iteration support so
        # variance can be characterized in one click.
        tg.addWidget(QLabel("Parallel workers:"), 4, 0, Qt.AlignRight)
        _pw_row = QWidget()
        _pwh = QHBoxLayout(_pw_row)
        _pwh.setContentsMargins(0, 0, 0, 0)
        _pwh.setSpacing(4)
        _pwh.addWidget(self._parallel_workers_spin)
        _pwh.addWidget(self._max_bw_btn)
        _pwh.addStretch(1)
        tg.addWidget(_pw_row, 4, 1)
        tg.addWidget(QLabel("Iterations:"), 4, 2, Qt.AlignRight)
        tg.addWidget(self._iterations_spin, 4, 3)
        cb_row = QHBoxLayout()
        cb_row.setSpacing(16)
        cb_row.addWidget(self._bidir_check)
        cb_row.addWidget(self._cpu_util_check)
        # v0.5.181 M-RE-1: sweep widgets inline on the checkbox row.
        # Visibility gated on test type via _refresh_sweep_visibility.
        cb_row.addSpacing(20)
        cb_row.addWidget(self._sweep_sizes_check)
        cb_row.addWidget(self._sweep_iters_spin)
        cb_row.addStretch(1)
        cb_holder = QWidget()
        cb_holder.setLayout(cb_row)
        tg.addWidget(cb_holder, 5, 0, 1, 4)
        tg.setColumnStretch(1, 1)
        tg.setColumnStretch(3, 1)
        # Sweep group visibility flips with test type (BW vs lat).
        self._test_combo.currentIndexChanged.connect(
            self._refresh_sweep_visibility)
        self._refresh_sweep_visibility()
        root.addWidget(test_box)

        # ── Action row
        action_row = QHBoxLayout()
        action_row.setSpacing(8)
        # v0.5.150: pre-flight check button. Probes every parsed
        # endpoint, surfaces same-subnet trap + DOWN ports, and
        # offers temporary test IPs.
        self._preflight_btn = QPushButton("🔍 Pre-flight check")
        self._preflight_btn.setToolTip(
            "Probe every endpoint for port state, link layer, IP "
            "addresses, and RoCEv2 GIDs. Detects the same-host "
            "same-subnet routing trap and offers temporary test "
            "IPs (runtime only — gone on reboot)."
        )
        self._preflight_btn.clicked.connect(self._on_preflight_clicked)
        action_row.addWidget(self._preflight_btn)
        self._export_btn = QPushButton("📄 Export report…")
        self._export_btn.setToolTip(
            "Save a self-contained HTML report of every topology "
            "run completed since this dialog opened. Includes the "
            "topology shape, parameters, per-pair × per-iteration "
            "rows, and the Σ summary."
        )
        self._export_btn.clicked.connect(self._on_export_report_clicked)
        action_row.addWidget(self._export_btn)
        self._start_btn = QPushButton("Start topology")
        self._start_btn.setDefault(True)
        self._start_btn.clicked.connect(self._on_start_clicked)
        self._stop_btn = QPushButton("Stop all")
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self._on_stop_clicked)
        action_row.addWidget(self._start_btn)
        action_row.addWidget(self._stop_btn)
        action_row.addSpacing(8)
        self._status_label = wrap(QLabel())
        self._set_status_neutral("Idle. Add endpoints + click Start topology.")
        action_row.addWidget(self._status_label, 1)
        root.addLayout(action_row)

        # ── v0.5.164: live progress widget — same as Blast.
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

        # ── v0.5.165: post-run summary card. Mirrors Blast's
        # headline display so operators see the big-number result
        # without scrolling through the per-pair grid.
        self._results_card = wrap(QLabel(""))
        self._results_card.setTextFormat(Qt.RichText)
        self._results_card.setVisible(False)
        root.addWidget(self._results_card)

        # ── Per-pair stats grid + TOTAL row
        stats_box = QGroupBox("Results")
        sv = QVBoxLayout(stats_box)
        sv.setContentsMargins(8, 4, 8, 4)
        self._stats_table = QTableWidget(0, 6)
        self._stats_table.setHorizontalHeaderLabels(
            ["#", "Server", "Client", "State", "BW Gbps", "MsgRate Mpps"]
        )
        self._stats_table.verticalHeader().setVisible(False)
        self._stats_table.setEditTriggers(QTableWidget.NoEditTriggers)
        hh = self._stats_table.horizontalHeader()
        hh.setSectionResizeMode(1, QHeaderView.Stretch)
        hh.setSectionResizeMode(2, QHeaderView.Stretch)
        for column in (0, 3, 4, 5):
            hh.setSectionResizeMode(column, QHeaderView.ResizeToContents)
        # v0.5.160 followup: 360 was excessive on the empty state.
        # Drop to 200 (enough to comfortably show ~8 rows) and let
        # the stretch=1 below grow it when needed. Stretch already
        # claims any freed vertical room.
        self._stats_table.setMinimumHeight(200)
        sv.addWidget(self._stats_table)
        self._total_label = wrap(QLabel())
        self._total_label.setStyleSheet("padding: 4px 0;")
        tint(self._total_label, "hint", "(no run yet)")
        sv.addWidget(self._total_label)
        root.addWidget(stats_box, 1)
        self._page = scroll_body(self, keep=0)

        self._refresh_pair_count()

    # ────────────────────────── pair-count preview ───────────────────

    def _say_pairs(self, kind: str, text: str) -> None:
        tint(self._pair_count_label, kind, plain(text))
        self._pair_count_label.setToolTip(text)

    def _current_shape(self) -> str:
        for sid, rb in self._shape_buttons.items():
            if rb.isChecked():
                return sid
        return SHAPE_MESH

    # ────────────────────────── pre-flight ─────────────────

    def _on_preflight_clicked(self) -> None:
        """Check all endpoints, each one on its own server."""
        srv_eps, srv_errs = parse_endpoint_block(self._server_edit.toPlainText())
        cli_eps, cli_errs = parse_endpoint_block(self._client_edit.toPlainText())
        if srv_errs or cli_errs:
            QMessageBox.warning(
                self, "Pre-flight check",
                "Fix endpoint parse errors before running pre-flight."
                + ("\n\nServer:\n" + "\n".join(srv_errs) if srv_errs else "")
                + ("\n\nClient:\n" + "\n".join(cli_errs) if cli_errs else ""),
            )
            return
        if not srv_eps or not cli_eps:
            QMessageBox.information(
                self, "Pre-flight check",
                "Fill in at least one server endpoint and one "
                "client endpoint.",
            )
            return
        try:
            pairs = [(_card(p.server), _card(p.client))
                     for p in expand_pairs(self._spec_from_ui(srv_eps, cli_eps))]
        except ValueError:      # more endpoints than this shape takes
            pairs = [(_card(s), _card(c)) for s in srv_eps for c in cli_eps]
        named = [(f"{side} {i}", ep) for side, eps in (("Server", srv_eps), ("Client", cli_eps))
                 for i, ep in enumerate(eps)]
        self._run_preflight(
            [(label, *_card(ep)) for label, ep in named],
            [self._chosen_gid(ep) for _label, ep in named], pairs)

    def _chosen_gid(self, ep: RdmaTopologyEndpoint) -> Optional[int]:
        """The GID index that the user wants. None: automatic."""
        if ep.gid_given:
            return ep.gid_index
        index = self._gid_index_spin.value()
        return index if index >= 0 else None

    def _use_test_addresses(self) -> None:
        self._gid_index_spin.setValue(-1)       # automatic
        for edit in (self._server_edit, self._client_edit):
            lines = edit.toPlainText().split("\n")
            for n, text in enumerate(lines):
                eps, _errors = parse_endpoint_block(text)
                if eps and eps[0].gid_given and self._test_address(_card(eps[0])):
                    lines[n] = re.sub(r"\s+gid=\S+", "", text)
            if edit.toPlainText() != "\n".join(lines):
                edit.setPlainText("\n".join(lines))
        self._plans = [replace(p, server=self._without_old_gid(p.server),
                               client=self._without_old_gid(p.client))
                       for p in self._plans]

    def _without_old_gid(self, ep: RdmaTopologyEndpoint) -> RdmaTopologyEndpoint:
        return replace(ep, gid_given=False) if self._test_address(_card(ep)) else ep

    # ────────────────────────── v0.5.147 loopback picker ──────────────

    def _open_loopback_picker(self) -> None:
        """One-click same-host setup. Two modes inside the picker:

          * Same-HCA loopback (default) — both endpoint editors
            get the SAME line. Canonical RDMA smoke test.
          * Two-HCA same-host (toggle in picker) — server and
            client editors get DIFFERENT device tokens on the same
            TG URL. Exercises the wire/driver path between sibling
            HCAs (e.g. `rocep…f0` ↔ `rocep…f1`).

        Either way: focused smoke test, replaces existing editor
        content rather than appending."""
        if not self._known_servers:
            return
        picker = _LoopbackPickerDialog(
            servers=self._known_servers,
            parent=self,
        )
        if picker.exec_() != QDialog.Accepted:
            return
        srv_line, cli_line = picker.selected_lines()
        if not srv_line or not cli_line:
            return
        self._server_edit.setPlainText(srv_line)
        self._client_edit.setPlainText(cli_line)

    # ────────────────────────── v0.5.143 endpoint picker ──────────────

    def _open_endpoint_picker(self, side: str) -> None:
        """Open the multi-server endpoint picker for the given side.

        side: "server" or "client" — determines which QPlainTextEdit
        receives the appended lines on accept.
        """
        if side not in ("server", "client"):
            return
        if not self._known_servers:
            return
        target = self._server_edit if side == "server" else self._client_edit
        title = (
            "Pick Server endpoints" if side == "server"
            else "Pick Client endpoints"
        )
        picker = _EndpointPickerDialog(
            servers=self._known_servers,
            title=title,
            parent=self,
        )
        if picker.exec_() != QDialog.Accepted:
            return
        chosen = picker.selected_lines()
        if not chosen:
            return
        self._add_lines(target, chosen)

    @staticmethod
    def _add_lines(target: QPlainTextEdit, chosen: Sequence[str]) -> None:
        """Add picked endpoints. One that is there already stays as it is, or
        takes the GID index that was picked now."""
        lines = [x for x in target.toPlainText().rstrip().split("\n") if x.strip()]
        for new in chosen:
            ep = parse_endpoint_line(new)
            for n, text in enumerate(lines):
                eps, _errors = parse_endpoint_block(text)
                if eps and _card(eps[0]) == _card(ep):
                    if ep.gid_given:
                        lines[n] = re.sub(r"\s+gid=\S+", "", text) + f" gid={ep.gid_index}"
                    break
            else:
                lines.append(new)
        target.setPlainText("\n".join(lines))

    def prefill(self, urls: Sequence[str]) -> None:
        """The servers that were selected in the main window: one with itself,
        two as a pair, more with the first one as the receiver. Each with its
        first card that is up."""
        cards: Dict[str, str] = {}

        def answered(url, data, err):
            devices = [] if answer_error(data, err) else data.get("devices") or []
            up = [d for d in devices if any(
                str(p.get("state")).upper() == "ACTIVE" for p in d.get("ports") or [])]
            cards[url] = (up or devices or [{}])[0].get("name") or "mlx5_0"
            if len(cards) < len(urls) or self._closed or (
                    self._server_edit.toPlainText() or self._client_edit.toPlainText()):
                return
            lines = [f"{u} {cards[u]}" for u in urls]
            self._server_edit.setPlainText(lines[0])
            self._client_edit.setPlainText("\n".join(lines[1:] or lines))
            if len(urls) > 1:
                self._shape_buttons[SHAPE_SINGLE if len(urls) == 2 else SHAPE_FAN_IN].setChecked(True)
        for url in urls:
            _get_async(self, f"{url}/api/rdma/devices",
                       lambda data, err, url=url: answered(url, data, err))

    def _refresh_pair_count(self) -> None:
        """Live-update the "X pairs" label as the operator types or
        switches shape. Catches obvious mismatches early
        (e.g. shape=single but 3 endpoints listed)."""
        # Guard: this slot can fire from setChecked() during _build_ui
        # before _pair_count_label / the text editors exist. Safe to
        # bail in that window — the call after _build_ui finishes will
        # render the correct initial state.
        if not hasattr(self, "_pair_count_label"):
            return
        if not hasattr(self, "_server_edit") or not hasattr(self, "_client_edit"):
            return
        srv_eps, srv_errs = parse_endpoint_block(self._server_edit.toPlainText())
        cli_eps, cli_errs = parse_endpoint_block(self._client_edit.toPlainText())
        all_errs = (
            [f"server: {e}" for e in srv_errs]
            + [f"client: {e}" for e in cli_errs]
        )
        if all_errs:
            self._say_pairs("bad", f"parse error: {all_errs[0]}")
            return
        if not srv_eps or not cli_eps:
            self._say_pairs("hint", "0 pairs")
            return
        # Trial expansion to count pairs (validation may still fail)
        try:
            spec = self._spec_from_ui(srv_eps, cli_eps)
            err = validate_spec(spec)
            if err:
                self._say_pairs("warn", err)
                return
            plans = expand_pairs(spec)
            self._say_pairs("good", f"{len(plans)} pair{'s' if len(plans) != 1 else ''}")
        except ValueError as e:
            self._say_pairs("warn", str(e))

    # ────────────────────────── spec building ────────────────────────

    def _common_opts(self) -> dict:
        """Shared workload params passed to every per-pair start."""
        opts = {
            "msg_size": int(self._msg_size_spin.value()),
            "qp_count": int(self._qp_count_spin.value()),
            **self._length_opts(),
            "mtu": int(self._mtu_combo.currentData() or _DEFAULT_MTU_CODE),
            "tx_depth": int(self._tx_depth_spin.value()),
            "bidirectional": bool(self._bidir_check.isChecked()),
            "cpu_util": bool(self._cpu_util_check.isChecked()),
            "report_gbits": True,
        }
        # v0.5.181 M-RE-1: sweep workload opts. Same shape as Blast
        # so the backend cmd builder (utils/rdma_perf.py) handles
        # both dialogs identically.
        if (self._sweep_sizes_check.isChecked()
                and self._sweep_sizes_check.isVisibleTo(self)):
            opts["sweep_sizes"] = True
            opts["iterations_per_size"] = int(
                self._sweep_iters_spin.value())
        return opts

    def _on_sweep_toggled(self, checked: bool) -> None:
        """v0.5.181 M-RE-1: greys out Message size + Messages
        when sweep is on (perftest -a ignores both)."""
        self._sweep_iters_spin.setEnabled(checked)
        self._msg_size_spin.setEnabled(not checked)
        self._messages_spin.setEnabled(not checked)

    def _refresh_sweep_visibility(self) -> None:
        """Hide sweep group on *_bw tests — same rationale as
        Blast: a BW sweep is multi-minute with no extra signal
        vs single-size BW.

        v0.5.181 B-1: preserve operator's sweep preference when
        Run-all is pumping the combo through BW + lat tests. Only
        auto-untick on operator-initiated combo change."""
        is_lat = (self._test_combo.currentData() or "").endswith("_lat")
        for w in (self._sweep_sizes_check, self._sweep_iters_spin):
            w.setVisible(is_lat)
        self._show_length_fields()
        run_all_active = (
            bool(getattr(self, "_remaining_tests", None))
            or not self._run_all_check.isEnabled())
        if (not is_lat
                and self._sweep_sizes_check.isChecked()
                and not run_all_active):
            self._sweep_sizes_check.setChecked(False)

    def _base_port(self) -> int:
        """0: automatic, the servers pick the ports."""
        port = self._base_port_spin.value()
        return port if port > self._base_port_spin.minimum() else 0

    def _spec_from_ui(self, srv_eps, cli_eps) -> RdmaTopologySpec:
        return RdmaTopologySpec(
            shape=self._current_shape(),
            server_endpoints=srv_eps,
            client_endpoints=cli_eps,
            test=str(self._test_combo.currentData() or "send_bw"),
            workload_opts=self._common_opts(),
            base_listen_port=self._base_port(),
        )

    # ────────────────────────── start / stop ─────────────────────────

    def _on_start_clicked(self) -> None:
        srv_eps, srv_errs = parse_endpoint_block(self._server_edit.toPlainText())
        cli_eps, cli_errs = parse_endpoint_block(self._client_edit.toPlainText())
        if srv_errs:
            self._set_status_error(f"server endpoints — {srv_errs[0]}")
            return
        if cli_errs:
            self._set_status_error(f"client endpoints — {cli_errs[0]}")
            return
        spec = self._spec_from_ui(srv_eps, cli_eps)
        try:
            plans = expand_pairs(spec)
        except ValueError as e:
            self._set_status_error(str(e))
            return
        last = spec.base_listen_port + len(plans) * self._parallel_workers_spin.value() - 1
        if spec.base_listen_port and last > 65535:
            self._set_status_error(
                f"This many pairs and workers need the ports up to {last}, and "
                "65535 is the last one. Use a lower Base port.")
            return
        self._begin()
        self._plans = plans
        self._maybe_populate_run_all_queue()
        self._check_cards([(_card(p.server), _card(p.client)) for p in plans])

    def _take_gids(self) -> None:
        def with_gid(ep, other):
            index = self._chosen_gid(ep)
            if index is None:
                index = self._gid_index_for(_card(ep), _card(other))
            return replace(ep, gid_index=index)
        self._plans = [replace(p, server=with_gid(p.server, p.client),
                               client=with_gid(p.client, p.server)) for p in self._plans]

    def _start_test(self) -> None:
        """One test with the settings of the fields, on the pairs of this run."""
        self._stats_table.setRowCount(0)
        self._prefetch_endpoint_devices(self._plans)
        self._run_opts = self._common_opts()
        gids = {ep.gid_index for p in self._plans for ep in (p.server, p.client)}
        self._begin_test({
            "shape": self._current_shape(),
            "test": self._test_combo.currentText(),
            "test_id": self._test_combo.currentData(),
            "iterations": int(self._iterations_spin.value()),
            "parallel_workers": int(self._parallel_workers_spin.value()),
            "msg_size": self._run_opts["msg_size"],
            "qp_count": self._run_opts["qp_count"],
            **self._length_asked(self._run_opts),
            "tx_depth": self._run_opts["tx_depth"],
            "gid_index": gids.pop() if len(gids) == 1 else "see endpoints",
            "mtu": self._mtu_combo.currentText(),
            "base_port": self._base_port() or "automatic",
            "bidirectional": self._run_opts["bidirectional"],
            "cpu_util": self._run_opts["cpu_util"],
            "sweep_sizes": bool(self._run_opts.get("sweep_sizes")),
            "iterations_per_size": self._run_opts.get("iterations_per_size"),
        })

    def _run_one_iteration(self) -> None:
        self._current_iter_base_row = self._stats_table.rowCount()
        self._populate_stats_table_skeleton(self._plans)
        self._refresh_stats_column_headers(is_lat=self._is_lat())
        self._stats_table.scrollToBottom()
        self._set_status_neutral("Starting perftest…")
        super()._run_one_iteration()

    def _is_lat(self) -> bool:
        return str(self._iteration_params.get("test_id")).endswith("_lat")

    def _make_workers(self) -> List[Worker]:
        """The workers of a pair differ in their port, handshake and CPU only.
        The first one runs on any CPU, each other one on its own."""
        params = self._iteration_params
        test, count = params["test_id"], params["parallel_workers"]
        workers = []
        where: Dict[str, Dict[str, None]] = {}      # {what: {card}}
        for plan in self._plans:
            plan = replace(plan, handshake_id=str(uuid.uuid4()))
            opts = {**self._run_opts, "note": f"Topology / {test} / pair {plan.pair_index}"}
            near = {side: self._worker_cpus(count, ep.tg_url.rstrip("/"), ep.device)
                    for side, ep in (("server", plan.server), ("client", plan.client))}
            for side, ep in (("server", plan.server), ("client", plan.client)):
                where.setdefault(near[side][2], {})[ep.display()] = None
            for index in range(count):
                server = server_start_payload(plan, test, opts)
                client = client_start_payload(plan, test, opts, peer_addr="")
                if index:
                    for side, body in (("server", server), ("client", client)):
                        cpus, numa_pin, _said = near[side]
                        body.update(handshake_id=f"{plan.handshake_id}-w{index}",
                                    note=f"{opts['note']} / worker {index}",
                                    cpu_pin=cpus[index], numa_pin=numa_pin)
                    if plan.listen_port:
                        server["listen_port"] = plan.listen_port + index * len(self._plans)
                workers.append(Worker(plan.pair_index, index,
                                      Half(plan.server.tg_url, server),
                                      Half(plan.client.tg_url, client)))
        self._where_workers_run = "" if count == 1 else "; ".join(
            said if len(where) == 1 else
            f"{', '.join(cards)}: {said}" for said, cards in where.items())
        return workers

    # ────────────────────────── table ─────────────────────────

    def _of_pair(self, pair: int) -> List[Worker]:
        return [w for w in self._workers if w.pair == pair]

    def _show_worker(self, worker: Worker, side: str = "") -> None:
        workers = self._of_pair(worker.pair)
        rows = [w.row() for w in workers if w.ended]
        if len(rows) == len(workers):
            self._show_pair_row(worker.pair, add_up(rows))
        else:
            bad = next((r for r in rows if r.get("error")), {})
            started = any(all(h.job_id for h in w.halves.values()) for w in workers)
            self._show_pair_row(worker.pair, {
                "state": ("running" if started else "starting")
                         + (", a worker failed" if bad else ""),
                "error": bad.get("error")})
        if not side and not worker.problem:
            self._set_status_neutral(f"Running. {self._where_workers_run}".strip())
        self._refresh_totals()

    def _show_pair_row(self, pair: int, values: Dict[str, Any]) -> None:
        row = self._current_iter_base_row + pair
        state = QTableWidgetItem(values["state"])
        state.setToolTip(values.get("error") or values["state"])
        self._stats_table.setItem(row, 3, state)
        first, second, decimals = (("lat_avg_us", "lat_p99_us", 2) if self._is_lat()
                                   else ("bw_gbps", "msgrate_mpps", 4))
        for column, name, digits in ((4, first, 2), (5, second, decimals)):
            value = values.get(name)
            self._stats_table.setItem(row, column, QTableWidgetItem(
                f"{value:.{digits}f}" if is_number(value) else "—"))

    def _on_stop_clicked(self) -> None:
        cut_off = {w.pair for w in self._workers if not w.ended}
        super()._on_stop_clicked()
        for pair in cut_off:
            self._show_pair_row(pair, {"state": "stopped"})

    def _part_rows(self) -> List[Dict[str, Any]]:
        rows = []
        for plan in self._plans:
            name = f"pair {plan.pair_index}"
            if self._iterations_total > 1:
                name += f" in iteration {self._iteration_idx + 1}"
            rows.append({**add_up([w.row() for w in self._of_pair(plan.pair_index)]),
                         "label": f"#{self._iteration_idx}.{plan.pair_index}",
                         "name": name})
        return rows

    def _on_max_bw_clicked(self) -> None:
        """Probe the first server endpoint's host topology, derive
        per-pair worker count = floor(NUMA-local cores / pair_count).
        Capped at 16. Falls back to 1 on probe failure."""
        srv_eps, srv_errs = parse_endpoint_block(self._server_edit.toPlainText())
        cli_eps, cli_errs = parse_endpoint_block(self._client_edit.toPlainText())
        if srv_errs or cli_errs or not srv_eps:
            self._set_status_error(
                "Fill in valid endpoints first.")
            return
        # Number of pairs the shape will produce — drives the cap.
        try:
            spec = self._spec_from_ui(srv_eps, cli_eps)
            plans = expand_pairs(spec)
            pair_count = max(1, len(plans))
        except Exception:
            pair_count = 1
        sample = srv_eps[0]
        url = sample.tg_url.rstrip("/")
        hca = sample.device

        self._set_status_neutral("Querying host topology…")
        self._ask_cpus_of({ep.tg_url.rstrip("/") for ep in srv_eps + cli_eps} - {url})

        def _on_info(data, err, _hca=hca, _pair_count=pair_count):
            error = answer_error(data, err)
            if error:
                self._set_status_error(
                    f"Could not read the CPUs of the server: {error}. "
                    f"Set Parallel workers manually."
                )
                return
            self._host_info_cache[url] = data
            try:
                from utils.rdma_host_info import pick_workers_for_hca
                pick = pick_workers_for_hca(
                    hca=_hca, requested=None, info=data)
            except Exception as exc:
                self._set_status_error(f"pick_workers failed: {exc}")
                return
            # Divide NUMA-local cores by pair count so we don't
            # oversubscribe (each pair will spawn `per_pair` workers
            # on each side).
            per_pair = max(1, int(pick.get("worker_count") or 1)
                           // _pair_count)
            per_pair = min(per_pair, 16)
            self._parallel_workers_spin.setValue(per_pair)
            # v0.5.181 P-1: log the picked cpus + numa pin at
            # click-time so the operator sees what Max BW chose
            # WITHOUT having to wait for the run to start. Sibling
            # parity with Blast's _on_max_bw_clicked.
            picked_cpus = pick.get("cpus") or []
            numa_pin = pick.get("numa_pin")
            self._set_status_neutral(
                f"🚀 {per_pair} worker(s)/pair × {_pair_count} "
                f"pair(s) = {per_pair * _pair_count} total · "
                f"cpus={format_cpus(picked_cpus)} · "
                f"numa={numa_pin}. {pick.get('reason', '')}"
            )

        _get_async(self, f"{url}/api/rdma/host_info",
                   _on_info, timeout=4.0)

    def _populate_stats_table_skeleton(self, plans: List[RdmaPairPlan]) -> None:
        """v0.5.160: append rows for THIS iteration. The table now
        carries every iteration's results stacked vertically — each
        pair's row sits at `_current_iter_base_row + pair_index`."""
        base = self._current_iter_base_row
        self._stats_table.setRowCount(base + len(plans))
        iter_idx = self._iteration_idx
        # In single-iteration mode use just the pair index for
        # back-compat. With Iterations > 1 use `<iter>.<pair>`.
        single_iter = self._iterations_total == 1
        for p in plans:
            row = base + p.pair_index
            label = (str(p.pair_index) if single_iter
                     else f"{iter_idx}.{p.pair_index}")
            self._stats_table.setItem(row, 0, QTableWidgetItem(label))
            for column, ep in ((1, p.server), (2, p.client)):
                cell = QTableWidgetItem(ep.display())
                cell.setToolTip(f"{ep.tg_url} {ep.device}, port {ep.ib_port}, "
                                f"GID index {self._gid_name(_card(ep), ep.gid_index)}")
                self._stats_table.setItem(row, column, cell)
            self._stats_table.setItem(row, 3, QTableWidgetItem("queued"))
            self._stats_table.setItem(row, 4, QTableWidgetItem("—"))
            self._stats_table.setItem(row, 5, QTableWidgetItem("—"))
        if single_iter:
            tint(self._total_label, "hint",
                 f"{len(plans)} pair{'s' if len(plans) != 1 else ''}"
                 f" queued. Waiting for first stats…")
        else:
            tint(self._total_label, "hint",
                 f"Iteration {iter_idx + 1}/{self._iterations_total} — "
                 f"{len(plans)} pair{'s' if len(plans) != 1 else ''}"
                 f" queued.")

    def _refresh_stats_column_headers(self, *, is_lat: bool) -> None:
        """v0.5.180 (re-audit H-RE-4): re-label the BW columns to
        Lat avg / Lat p99 when the data on the wire is lat data.
        Pre-fix the headers said "BW Gbps / MsgRate Mpps" forever
        — even with lat values written into the cells, the column
        labels misled the operator into reading µs as Gbps.

        Cheap to call every poll — `setHorizontalHeaderLabels` on
        QTableWidget is a no-op when text is unchanged."""
        if is_lat:
            labels = ["#", "Server", "Client", "State",
                      "Lat avg (µs)", "Lat p99 (µs)"]
        else:
            labels = ["#", "Server", "Client", "State",
                      "BW Gbps", "MsgRate Mpps"]
        # Track to avoid spurious re-paints; the actual setter
        # below short-circuits internally but the .text() check
        # keeps logs / change events quiet.
        current = self._stats_table.horizontalHeaderItem(4)
        if current is not None and current.text() == labels[4]:
            return
        self._stats_table.setHorizontalHeaderLabels(labels)

    def _what_runs(self) -> str:
        return f"{len(self._plans)} pair{'s' if len(self._plans) != 1 else ''}"

    def _refresh_totals(self) -> None:
        """The line below the table, for the iteration that runs."""
        pairs = [self._of_pair(p.pair_index) for p in self._plans]
        done = [add_up([w.row() for w in workers]) for workers in pairs
                if all(w.ended for w in workers)]
        failed = sum(1 for row in done if row.get("error"))
        parts = [self._what_runs(), f"{len(pairs) - len(done)} running", f"{len(done)} done"]
        if failed:
            parts.append(f"{failed} failed")
        if any(has_value(row) for row in done):
            total = add_up([{**row, "error": ""} for row in done])
            so_far = "" if len(done) == len(pairs) else " so far"
            if self._is_lat():
                parts.append(f"<b>LAT AVG{so_far}: {total['lat_avg_us']:.2f} µs</b>")
            else:
                parts.append(f"<b>TOTAL BW{so_far}: {total['bw_gbps']:.2f} Gbps</b>")
        if self._iterations_total > 1:
            parts.insert(0, f"Iteration {self._iteration_idx + 1}/{self._iterations_total}")
        tint(self._total_label, "hint", " &nbsp;|&nbsp; ".join(parts))

    def _append_run_log_entry(self, stopped: bool = False) -> Dict[str, Any]:
        entry = super()._append_run_log_entry(stopped)
        big = headline(entry)
        if big:
            said = f"{big['number']} {big['unit']}, {big['tail'][0]}"
            tint(self._total_label, "hint",
                 f"<b>{'LAT AVG' if self._is_lat() else 'TOTAL BW'}: {said}</b>")
            if self._iterations_total > 1:
                self._append_summary_row(entry, big)
        else:
            tint(self._total_label, "bad" if entry["state"] == "failed" else "warn",
                 plain(entry["error"]))
        return entry

    def _append_summary_row(self, entry: Dict[str, Any], big: Dict[str, Any]) -> None:
        """The Σ row below the rows of all iterations."""
        summary = entry["summary"]
        row = self._stats_table.rowCount()
        self._stats_table.setRowCount(row + 1)

        def spread(name, unit, digits):
            low, high = (summary.get(f"{name}_{end}_{unit}") for end in ("min", "max"))
            return (f"  (min {low:.{digits}f} / max {high:.{digits}f})"
                    if is_number(low) and is_number(high) else "")
        if self._is_lat():
            cells = [big["number"] + spread("lat", "us", 2), big["second"]]
        else:
            cells = [big["number"] + spread("bw", "gbps", 2),
                     big["second"] + spread("msgrate", "mpps", 4)]
        for column, text in enumerate(
                ["Σ", f"{summary['iterations']} iterations", big["tail"][0],
                 entry["state"], *cells]):
            item = QTableWidgetItem(text)
            item.setToolTip(text)
            self._stats_table.setItem(row, column, item)
        self._stats_table.scrollToBottom()

    def _result_notes(self, entry: Dict[str, Any]) -> List[str]:
        params = entry.get("params") or {}
        notes = [str(params["shape"])] if params.get("shape") else []
        if (params.get("parallel_workers") or 1) > 1:
            notes.append(f"{params['parallel_workers']} workers per pair")
        return notes + super()._result_notes(entry)

    def _entry_details(self) -> Dict[str, Any]:
        details: Dict[Tuple[str, CardPort], Dict[str, Any]] = {}
        for p in self._plans:
            for side, ep in (("server", p.server), ("client", p.client)):
                one = details.setdefault((side, _card(ep)), {
                    "side": side, "tg": ep.tg_url, "hca": ep.device, "ib_port": ep.ib_port,
                    "gid": [], "pair_index": p.pair_index,
                    "device": self._endpoint_device_cache.get(ep.tg_url, {}).get(ep.device)})
                gid = self._gid_name(_card(ep), ep.gid_index)
                if gid not in one["gid"]:
                    one["gid"].append(gid)
        return {
            "kind": "topology",
            "endpoints": {"pairs": [
                {"idx": p.pair_index, "server": p.server.display(), "client": p.client.display()}
                for p in self._plans]},
            "endpoint_details": [{**d, "gid": ", ".join(d["gid"])} for d in details.values()],
        }

    def _prefetch_endpoint_devices(self, plans: List[RdmaPairPlan]) -> None:
        """The report shows NIC type, driver, link rate and firmware of each
        card. Without an answer it shows only the name."""
        def answered(url, data, err):
            if answer_error(data, err):
                return
            self._endpoint_device_cache[url] = {
                d["name"]: d
                for d in (data.get("devices") or [])
                if isinstance(d, dict) and d.get("name")
            }
        for url in {ep.tg_url for p in plans for ep in (p.server, p.client)}:
            _get_async(self, f"{url}/api/rdma/devices",
                       lambda data, err, url=url: answered(url, data, err),
                       timeout=6.0)


# ─────────────────────────────────── v0.5.143 endpoint picker dialog ──


class _EndpointPickerDialog(Tinted):
    """Multi-server RDMA endpoint picker.

    Renders a tree: one top-level row per known TG, lazily populated
    with one checkable child per RDMA HCA via /api/rdma/devices. On
    accept, ``selected_lines()`` returns the list of
    ``"<tg_url> <device>"`` strings ready to drop into the parent
    dialog's QPlainTextEdit, with ``gid=N`` when one was chosen from the
    list of a ticked card. Port and label can be typed by hand.
    """

    def __init__(
        self,
        servers: List[Tuple[str, str]],
        *,
        title: str = "Pick RDMA endpoints",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumSize(540, 420)
        self._servers: List[Tuple[str, str]] = list(servers)
        self._selected: List[str] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(6)

        hdr = hint(
            "Select one or more <b>(server, HCA)</b> pairs. Accepted "
            "rows append to the endpoint list as "
            "<code>&lt;tg_url&gt; &lt;device&gt;</code> lines."
        )
        hdr.setWordWrap(True)
        root.addWidget(hdr)

        self._tree = QTreeWidget()
        self._tree.setColumnCount(4)
        self._tree.setHeaderLabels(["Endpoint", "State", "Vendor / FW", "GID index"])
        self._tree.setRootIsDecorated(True)
        self._tree.itemChanged.connect(self._on_item_changed)
        root.addWidget(self._tree, 1)

        self._status = QLabel("")
        self._status.setWordWrap(True)
        self._status.setStyleSheet("font-size: 11px;")
        root.addWidget(self._status)

        btns = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel
        )
        btns.accepted.connect(self._on_accept)
        btns.rejected.connect(self.reject)
        root.addWidget(btns)

        for url, label in self._servers:
            self._add_server_row(url, label)

        # Kick off the probes after the dialog is shown so we don't
        # block exec_.
        QTimer.singleShot(0, self._probe_all)

    def _add_server_row(self, url: str, label: str) -> None:
        item = QTreeWidgetItem([f"{label} — {url}", "(probing…)", ""])
        item.setData(0, Qt.UserRole, ("server", url))
        # Top-level rows aren't selectable/checkable — only the
        # devices under them are.
        item.setExpanded(True)
        self._tree.addTopLevelItem(item)

    def _probe_all(self) -> None:
        for i in range(self._tree.topLevelItemCount()):
            item = self._tree.topLevelItem(i)
            _, url = item.data(0, Qt.UserRole)
            self._probe_one(item, url)

    def _probe_one(self, parent_item: QTreeWidgetItem, url: str) -> None:
        def _on_done(data, err, _parent=parent_item, _url=url):
            # Qt may have already deleted the dialog by the time the
            # response lands (closeEvent during in-flight probe).
            try:
                parent_text = _parent.text(0)
            except RuntimeError:
                return
            error = answer_error(data, err)
            if error:
                _parent.setText(1, "error")
                _parent.setToolTip(1, error)
                self._set_status(
                    f"{_url}: {error}", error=True,
                )
                return
            devices = (data or {}).get("devices") or []
            if not devices:
                _parent.setText(1, "no HCAs")
                return
            _parent.setText(1, f"{len(devices)} HCA(s)")
            for dev in devices:
                name = dev.get("name", "?")
                vendor = dev.get("vendor", "") or ""
                fw = dev.get("fw_version", "") or ""
                ports = dev.get("ports") or []
                if ports:
                    p = ports[0]
                    state = (p.get("state") or "").upper()
                    rate = p.get("rate") or ""
                    state_str = f"{state} {rate}".strip()
                else:
                    state_str = ""
                child = QTreeWidgetItem([
                    name, state_str,
                    (vendor + " / " + fw).strip(" /"),
                ])
                child.setFlags(child.flags() | Qt.ItemIsUserCheckable)
                child.setCheckState(0, Qt.Unchecked)
                child.setData(0, Qt.UserRole, ("device", _url, name))
                _parent.addChild(child)
            _parent.setExpanded(True)
            self._fit_columns()

        _get_async(
            self, f"{url.rstrip('/')}/api/rdma/devices", _on_done,
            timeout=6.0,
        )

    def _fit_columns(self) -> None:
        """The names of the cards are what one picks by: show them whole."""
        for column in (0, 1, 3):
            self._tree.resizeColumnToContents(column)

    def _on_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        """Offer the GIDs of a card that was ticked."""
        data = item.data(0, Qt.UserRole)
        if column or not data or data[0] != "device" or item.checkState(0) != Qt.Checked \
                or self._tree.itemWidget(item, 3):
            return
        combo = QComboBox()
        combo.addItem("automatic", None)
        self._tree.setItemWidget(item, 3, combo)

        def answered(data, err):
            for row in [] if answer_error(data, err) else gid_rows(data.get("gids")):
                if row[0] is not None:
                    combo.addItem(gid_text(row), row[0])
            self._tree.setColumnWidth(3, max(self._tree.columnWidth(3),
                                             combo.sizeHint().width()))
        self._tree.setColumnWidth(3, combo.sizeHint().width())
        _get_async(self, probe_url((data[1], data[2], 1)), answered)

    def _set_status(self, msg: str, *, error: bool = False) -> None:
        tint(self._status, "bad" if error else "hint", escape(msg))

    def _on_accept(self) -> None:
        chosen: List[str] = []
        for i in range(self._tree.topLevelItemCount()):
            srv = self._tree.topLevelItem(i)
            for j in range(srv.childCount()):
                child = srv.child(j)
                if child.checkState(0) != Qt.Checked:
                    continue
                data = child.data(0, Qt.UserRole)
                if not data or data[0] != "device":
                    continue
                _, url, dev = data
                combo = self._tree.itemWidget(child, 3)
                gid = combo.currentData() if combo else None
                chosen.append(f"{url} {dev}" + ("" if gid is None else f" gid={gid}"))
        self._selected = chosen
        self.accept()

    def selected_lines(self) -> List[str]:
        return list(self._selected)


# ─────────────────────────────────── v0.5.147 loopback picker dialog ──


class _LoopbackPickerDialog(Tinted):
    """Same-host RDMA test picker — covers two related modes:

      1. **Same-HCA loopback** (default): the canonical smoke test.
         Both perftest sides use the SAME HCA on the same TG.
         Verbs bounces internally; no wire needed.
      2. **Same-host different HCAs** (toggle the checkbox):
         server + client perftest processes run on the same TG
         but bind to DIFFERENT HCAs (e.g. dual-port NIC
         `rocep43s0f0` ↔ `rocep43s0f1`). Exercises the wire +
         driver path between sibling devices. Whether this works
         depends on whether the two ports are cabled / share a
         switch / have firmware internal-loopback enabled.

    Returns one or two `<tg_url> <hca>` lines via
    `selected_lines() → (server_line, client_line)`. In same-HCA
    mode both strings are identical; in two-HCA mode they differ
    only in the device token.
    """

    def __init__(
        self,
        servers: List[Tuple[str, str]],
        *,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Same-host RDMA Test — Pick HCA(s)")
        self.setMinimumWidth(460)
        self._servers = list(servers)
        # v0.5.148: tuple of two lines. In same-HCA mode they're
        # identical; in different-HCA mode they share the URL but
        # have different device tokens.
        self._chosen_lines: Tuple[str, str] = ("", "")

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        hdr = hint(
            "Pick one <b>(TG, HCA)</b> for a same-HCA loopback "
            "(default), or check <b>two HCAs (same host)</b> to "
            "exercise the wire/driver path between two RoCE "
            "devices on one TG (e.g. <code>rocep43s0f0</code> "
            "↔ <code>rocep43s0f1</code>)."
        )
        hdr.setWordWrap(True)
        root.addWidget(hdr)

        grid = QGridLayout()
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(4)

        grid.addWidget(QLabel("Server (TG):"), 0, 0, Qt.AlignRight)
        self._server_combo = QComboBox()
        for url, label in self._servers:
            self._server_combo.addItem(f"{label} — {url}", userData=url)
        self._server_combo.currentIndexChanged.connect(self._probe_devices)
        grid.addWidget(self._server_combo, 0, 1, 1, 2)

        # v0.5.148: server-side HCA combo. Renamed from the v0.5.147
        # `_device_combo` so the two-HCA mode can refer to it
        # unambiguously.
        grid.addWidget(QLabel("Server HCA:"), 1, 0, Qt.AlignRight)
        self._server_device_combo = QComboBox()
        self._server_device_combo.setMinimumWidth(220)
        self._server_device_combo.addItem("(probing…)", userData=None)
        grid.addWidget(self._server_device_combo, 1, 1, 1, 2)

        # v0.5.148: mode toggle. Hidden by default — operator opts
        # in. When checked the client HCA row enables.
        self._two_hca_check = QCheckBox(
            "Use a DIFFERENT HCA on the client side "
            "(same-host two-port test)"
        )
        self._two_hca_check.setToolTip(
            "Server and client perftest run on the same TG but "
            "bind to different RDMA HCAs. Tests the path between "
            "two RoCE devices on one host (loopback cable, shared "
            "switch, or firmware internal port-to-port "
            "loopback). Use this when you've confirmed single-HCA "
            "loopback works and want to validate the wire too."
        )
        self._two_hca_check.toggled.connect(self._on_two_hca_toggled)
        grid.addWidget(self._two_hca_check, 2, 0, 1, 3)

        # v0.5.148: client-side HCA combo, only enabled when the
        # two-HCA checkbox is set.
        self._client_hca_label = QLabel("Client HCA:")
        self._client_hca_label.setEnabled(False)
        grid.addWidget(self._client_hca_label, 3, 0, Qt.AlignRight)
        self._client_device_combo = QComboBox()
        self._client_device_combo.setMinimumWidth(220)
        self._client_device_combo.setEnabled(False)
        self._client_device_combo.addItem("(probing…)", userData=None)
        grid.addWidget(self._client_device_combo, 3, 1, 1, 2)

        grid.setColumnStretch(1, 1)
        root.addLayout(grid)

        self._status = QLabel("")
        self._status.setWordWrap(True)
        self._status.setStyleSheet("font-size: 11px;")
        root.addWidget(self._status)

        btns = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel
        )
        self._ok_btn = btns.button(QDialogButtonBox.Ok)
        self._ok_btn.setEnabled(False)
        btns.accepted.connect(self._on_accept)
        btns.rejected.connect(self.reject)
        root.addWidget(btns)

        # Kick off the first probe.
        QTimer.singleShot(0, self._probe_devices)

    def _on_two_hca_toggled(self, checked: bool) -> None:
        """v0.5.148: enable/disable the client HCA row when the
        toggle changes. We auto-pick a sensible default for the
        client side (the NEXT device after the server's pick) so
        the operator doesn't have to think about it for the common
        dual-port case."""
        self._client_hca_label.setEnabled(checked)
        self._client_device_combo.setEnabled(checked)
        if checked:
            # Default: pick a different device than the server's
            # current selection when there are at least two.
            self._auto_pick_client_device()
        self._refresh_ok_button()

    def _auto_pick_client_device(self) -> None:
        """When two-HCA mode is enabled, pre-select the next
        device after the server's pick — common dual-port case
        (rocep…f0 + rocep…f1) becomes one-click."""
        if self._client_device_combo.count() == 0:
            return
        srv_dev = self._server_device_combo.currentData()
        if not srv_dev:
            return
        srv_idx = self._client_device_combo.findData(srv_dev)
        # Pick the next index; wrap to 0 if at end.
        if srv_idx < 0:
            target = 0
        else:
            target = (srv_idx + 1) % self._client_device_combo.count()
        # Skip placeholder items (userData=None).
        for off in range(self._client_device_combo.count()):
            idx = (target + off) % self._client_device_combo.count()
            if self._client_device_combo.itemData(idx) is not None:
                self._client_device_combo.setCurrentIndex(idx)
                break

    def _refresh_ok_button(self) -> None:
        """OK enabled when:
          * server HCA combo has a real selection, AND
          * if two-HCA mode is on, client HCA combo also has a
            real selection that's different from the server's.
        """
        srv_dev = self._server_device_combo.currentData()
        if not srv_dev:
            self._ok_btn.setEnabled(False)
            return
        if not self._two_hca_check.isChecked():
            self._ok_btn.setEnabled(True)
            return
        cli_dev = self._client_device_combo.currentData()
        if not cli_dev:
            self._ok_btn.setEnabled(False)
            return
        # Same device on both sides in two-HCA mode is a UX bug —
        # operator wanted DIFFERENT HCAs. Fall back to disabling
        # OK with a status hint rather than silently writing the
        # same line twice.
        if srv_dev == cli_dev:
            tint(self._status, "bad",
                 "Two-HCA mode needs different devices — pick a "
                 "different Client HCA, or uncheck the box to use "
                 "the same HCA on both sides.")
            self._ok_btn.setEnabled(False)
            return
        self._ok_btn.setEnabled(True)

    def _probe_devices(self) -> None:
        """Fetch /api/rdma/devices on the currently-selected TG.
        Repopulates BOTH device combos (server + client) with the
        response. v0.5.148: was single-combo before."""
        if not hasattr(self, "_server_device_combo"):
            return
        url = self._server_combo.currentData()
        if not url:
            return
        self._server_device_combo.clear()
        self._server_device_combo.addItem("(probing…)", userData=None)
        self._client_device_combo.clear()
        self._client_device_combo.addItem("(probing…)", userData=None)
        self._ok_btn.setEnabled(False)

        def _on_done(data, err, _url=url):
            try:
                self._server_device_combo.count()
            except RuntimeError:
                return
            self._server_device_combo.clear()
            self._client_device_combo.clear()
            error = answer_error(data, err)
            if error:
                self._server_device_combo.addItem("(no answer)", userData=None)
                self._client_device_combo.addItem("(no answer)", userData=None)
                tint(self._status, "bad", escape(f"{_url}: {error}"))
                self._ok_btn.setEnabled(False)
                return
            devices = (data or {}).get("devices") or []
            if not devices:
                self._server_device_combo.addItem(
                    "(no HCAs)", userData=None)
                self._client_device_combo.addItem(
                    "(no HCAs)", userData=None)
                tint(self._status, "bad",
                     "No RDMA HCAs on this TG — verify RDMA is "
                     "installed (Tools → RDMA → Setup RDMA…).")
                self._ok_btn.setEnabled(False)
                return
            for dev in devices:
                name = dev.get("name", "?")
                ports = dev.get("ports") or []
                state = ""
                if ports:
                    p = ports[0]
                    state = f"  ({(p.get('state') or '').upper()})"
                self._server_device_combo.addItem(
                    f"{name}{state}", userData=name)
                self._client_device_combo.addItem(
                    f"{name}{state}", userData=name)
            # v0.5.148: hint when only one HCA is present — the
            # two-HCA mode is meaningless then. Don't disable
            # the checkbox (operator might want to swap TGs);
            # just nudge.
            if len(devices) < 2:
                tint(self._status, "warn", escape(
                    f"{len(devices)} HCA on {_url}. "
                    f"Two-HCA mode needs at least 2 HCAs on the "
                    f"same TG."))
            else:
                tint(self._status, "hint", escape(f"{len(devices)} HCA(s) on {_url}."))
            # If two-HCA mode is already on, re-pick the client
            # default (the response just arrived).
            if self._two_hca_check.isChecked():
                self._auto_pick_client_device()
            # And signal-wire the server combo so the auto-pick
            # tracks the operator's choice.
            try:
                self._server_device_combo.currentIndexChanged.disconnect()
            except (TypeError, RuntimeError):
                pass
            self._server_device_combo.currentIndexChanged.connect(
                self._on_server_device_changed)
            self._client_device_combo.currentIndexChanged.connect(
                self._refresh_ok_button)
            self._refresh_ok_button()

        _get_async(self, f"{url.rstrip('/')}/api/rdma/devices",
                   _on_done, timeout=6.0)

    def _on_server_device_changed(self, *_args) -> None:
        """When the operator changes the server-side HCA, if
        two-HCA mode is on, slide the client pick to the next
        device. Same one-click ergonomics."""
        if self._two_hca_check.isChecked():
            self._auto_pick_client_device()
        self._refresh_ok_button()

    def _on_accept(self) -> None:
        url = self._server_combo.currentData()
        srv_dev = self._server_device_combo.currentData()
        if not url or not srv_dev:
            return
        srv_line = f"{url} {srv_dev}"
        if self._two_hca_check.isChecked():
            cli_dev = self._client_device_combo.currentData()
            if not cli_dev or cli_dev == srv_dev:
                # Defensive — _refresh_ok_button should have
                # blocked this, but don't trust UI invariants.
                return
            cli_line = f"{url} {cli_dev}"
        else:
            cli_line = srv_line
        self._chosen_lines = (srv_line, cli_line)
        self.accept()

    def selected_lines(self) -> Tuple[str, str]:
        """Return the (server_line, client_line) pair. In same-HCA
        loopback mode both strings are identical."""
        return self._chosen_lines
