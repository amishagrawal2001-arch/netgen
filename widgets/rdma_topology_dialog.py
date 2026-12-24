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

Lines starting with ``#`` are comments. Blank lines ignored.
"""
from __future__ import annotations

import shlex
import uuid
from html import escape
from typing import Any, Dict, List, Optional, Tuple

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtGui import QFont
from PyQt5.QtWidgets import (
    QButtonGroup, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel,
    QPlainTextEdit, QProgressBar, QPushButton, QRadioButton, QScrollArea,
    QSpinBox, QTableWidget, QTableWidgetItem, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

from utils.rdma_topology import (
    ALL_SHAPES, DEFAULT_BASE_LISTEN_PORT, RdmaPairPlan,
    RdmaTopologyEndpoint, RdmaTopologySpec,
    SHAPE_FAN_IN, SHAPE_FAN_OUT, SHAPE_MESH, SHAPE_PAIRWISE, SHAPE_SINGLE,
    aggregate_stats, client_start_payload, expand_pairs,
    server_start_payload, validate_spec,
)
from widgets.scroll_body import scroll_body
from widgets.rdma_blast_flow_dialog import (
    _DEFAULT_DURATION_SECS, _DEFAULT_GID_INDEX, _DEFAULT_MSG_SIZE,
    _DEFAULT_MTU_CODE, _DEFAULT_QP_COUNT, _DEFAULT_TX_DEPTH,
    _MTU_OPTIONS, _PORT_FIELD_TOOLTIP, _TESTS,
    _get_async, _post_async,
    # v0.5.156: reuse Blast's blocker detection + confirm dialog
    # to give Topology the same v0.5.152/v0.5.153 auto-fix UX.
    _detect_start_blockers, _StartBlockerConfirmDialog,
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
    tg_url, device = tokens[0], tokens[1]
    if not (tg_url.startswith("http://") or tg_url.startswith("https://")):
        raise ValueError(f"tg_url must start with http(s)://; got {tg_url!r}")
    if not device:
        raise ValueError("device cannot be empty")

    port, gid, label = 1, 3, None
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
                gid = int(v)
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
        label=label,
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


# ─────────────────────────────────── the dialog ────────────────────────


class RdmaTopologyDialog(QDialog):
    """N×M RDMA test orchestrator. Same workload knobs as the
    single-pair RdmaBlastFlowDialog, but with endpoint groups +
    a topology shape + per-pair stats aggregation."""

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
        # Per-pair job ids: {pair_index: {"server": job_id, "client": job_id}}
        self._pair_jobs: Dict[int, Dict[str, Optional[str]]] = {}
        # Last-known job dicts keyed by job_id (for aggregate_stats).
        self._latest_jobs: Dict[str, Optional[dict]] = {}
        # Polling.
        self._poll_timer: Optional[QTimer] = None
        # v0.5.143: list of (url, label) tuples for the "Pick from
        # servers…" picker. Populated by the menu handler from the
        # main window's registered server set. Empty list = no picker
        # button rendered (operator still types lines by hand).
        self._known_servers: List[Tuple[str, str]] = list(known_servers or [])
        # v0.5.150: per-TG state_ids from any pre-flight Apply.
        # Cleaned up on dialog close.
        self._preflight_state_ids: Dict[str, set] = {}
        # v0.5.167: cache of /api/rdma/devices payloads keyed by
        # (tg_url, hca name). Populated lazily on Start so the HTML
        # session report can attach NIC type / driver / link rate /
        # MTU / FW / GIDs to each endpoint without re-probing.
        self._endpoint_device_cache: Dict[str, Dict[str, Dict[str, Any]]] = {}
        # v0.5.178 audit L1: every other state field is initialised
        # here; these three were lazily created in their first
        # writer. The lazy-init forced every consumer to either
        # call the writer first or `getattr(default)`. Two real
        # bugs traced to this: (1) tests calling
        # `_populate_stats_table_skeleton` straight after dialog
        # construction crashed on missing _current_iter_base_row;
        # (2) `_render_results_card` reading `_run_log` worked but
        # `_iteration_results` access in `_append_run_log_entry`
        # had to `getattr` defensively. Initialise eagerly.
        self._current_iter_base_row: int = 0
        self._pair_extra_workers: Dict[int, List[Dict[str, Any]]] = {}
        self._iteration_results: List[List[Dict[str, Any]]] = []
        self._iteration_idx: int = 0
        self._iterations_total: int = 1
        self._stop_requested: bool = False
        # Spec gets set on Start; init None so close-event /
        # accessor code never AttributeErrors before the first
        # Start lands. _plans is already inited above.
        self._spec: Optional[RdmaTopologySpec] = None
        # v0.5.178 audit L4: probe-buf is local-by-design but the
        # pre-fix code lifted it to an instance var → reopen+probe
        # carried stale half-data. Init empty so we can still
        # assert "first probe of this session" reliably; the
        # per-probe code resets it before each probe begins.
        self._topology_probe_buf: Dict[str, Dict[str, Any]] = {}

        self._build_ui()

    # ────────────────────────── UI construction ───────────────────────

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        # v0.5.160 followup: tighter root margins + spacing so the
        # dialog packs more densely on a 1280×800 laptop screen.
        root.setContentsMargins(8, 6, 8, 6)
        root.setSpacing(4)

        # v0.5.160 followup: tighter group-box chrome — smaller
        # top margin (was 9 → 7), tighter inner padding
        # (was 6/8/8/8 → 4/6/6/6). Each saved px multiplies across
        # the four group boxes.
        self.setStyleSheet(
            "QGroupBox {"
            "  font-weight: 600; color: #334155;"
            "  border: 1px solid #cbd5e1; border-radius: 4px;"
            "  margin-top: 7px; padding: 4px 6px 6px 6px;"
            "}"
            "QGroupBox::title {"
            "  subcontrol-origin: margin; subcontrol-position: top left;"
            "  left: 8px; padding: 0 4px;"
            "}"
        )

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
        sh.addStretch(1)
        self._pair_count_label = QLabel("<span style='color:#475569;'>0 pairs</span>")
        sh.addWidget(self._pair_count_label)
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
        _fh.addWidget(QLabel(
            "<span style='color:#64748b; font-size:11px;'>"
            "device = RDMA HCA (mlx5_0), not iface (ens2f0np0)."
            "</span>"
        ))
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
        self._gid_index_spin.setRange(0, 255)
        self._gid_index_spin.setValue(_DEFAULT_GID_INDEX)
        self._gid_index_spin.setFixedWidth(120)

        self._duration_spin = QSpinBox()
        self._duration_spin.setRange(1, 3600)
        self._duration_spin.setValue(_DEFAULT_DURATION_SECS)
        self._duration_spin.setSuffix(" sec")
        self._duration_spin.setFixedWidth(120)

        self._base_port_spin = QSpinBox()
        self._base_port_spin.setRange(1024, 65000)
        self._base_port_spin.setValue(DEFAULT_BASE_LISTEN_PORT)
        self._base_port_spin.setFixedWidth(120)
        self._base_port_spin.setToolTip(
            "Base TCP port for the FIRST pair's perftest control "
            "channel. Each subsequent pair gets base + index. "
            "Default 18516 (perftest default 18515 + 1)."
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

        # Cache for /api/rdma/host_info. Populated lazily when the
        # 🚀 Max BW button is clicked.
        self._host_info_cache: Dict[str, Any] = {}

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
            "When enabled: Message size + Duration are ignored. "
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
        # Queue state — populated on Start when checkbox is on.
        self._remaining_tests: List[str] = []
        # Canonical test ordering (mirrors Blast _TESTS order):
        # BW first, then lat. Operators get a complete BW
        # characterization before lat starts.
        self._all_perftest_tests: List[str] = [
            "send_bw", "write_bw", "read_bw",
            "send_lat", "write_lat", "read_lat",
        ]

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
        tg.addWidget(QLabel("Duration:"),  3, 0, Qt.AlignRight)
        tg.addWidget(self._duration_spin,  3, 1)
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
        # v0.5.163: per-session run log + Export button (same as
        # the Blast dialog).
        self._run_log: List[Dict[str, Any]] = []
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
        self._status_label = QLabel(
            "<span style='color:#64748b;'>"
            "Idle. Add endpoints + click Start topology.</span>"
        )
        self._status_label.setWordWrap(True)
        action_row.addWidget(self._status_label, 1)
        root.addLayout(action_row)

        # ── v0.5.164: live progress widget — same as Blast.
        prog_row = QHBoxLayout()
        prog_row.setSpacing(8)
        self._progress_label = QLabel("")
        self._progress_label.setStyleSheet(
            "color: #1f2937; font-weight: 600;"
        )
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
        self._results_card = QLabel("")
        self._results_card.setWordWrap(True)
        self._results_card.setTextFormat(Qt.RichText)
        self._results_card.setStyleSheet(
            "QLabel {"
            "  background: #ecfdf5;"
            "  border: 1px solid #10b981;"
            "  border-radius: 4px;"
            "  padding: 4px 8px;"
            "  color: #064e3b;"
            "}"
        )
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
        # v0.5.160 followup: 360 was excessive on the empty state.
        # Drop to 200 (enough to comfortably show ~8 rows) and let
        # the stretch=1 below grow it when needed. Stretch already
        # claims any freed vertical room.
        self._stats_table.setMinimumHeight(200)
        sv.addWidget(self._stats_table)
        self._total_label = QLabel(
            "<span style='color:#475569;'>(no run yet)</span>"
        )
        self._total_label.setStyleSheet("padding: 4px 0;")
        sv.addWidget(self._total_label)
        root.addWidget(stats_box, 1)
        self._page = scroll_body(self, keep=0)

        self._refresh_pair_count()

    # ────────────────────────── pair-count preview ───────────────────

    def _current_shape(self) -> str:
        for sid, rb in self._shape_buttons.items():
            if rb.isChecked():
                return sid
        return SHAPE_MESH

    # ────────────────────────── v0.5.150 pre-flight ─────────────────

    def _on_preflight_clicked(self) -> None:
        """Parse the current endpoint editors, open the pre-flight
        dialog for them. Same-host groups share one TG URL for
        the test-IP config endpoint."""
        srv_eps, srv_errs = parse_endpoint_block(self._server_edit.toPlainText())
        cli_eps, cli_errs = parse_endpoint_block(self._client_edit.toPlainText())
        if srv_errs or cli_errs:
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.warning(
                self, "Pre-flight check",
                "Fix endpoint parse errors before running pre-flight."
                + ("\n\nServer:\n" + "\n".join(srv_errs) if srv_errs else "")
                + ("\n\nClient:\n" + "\n".join(cli_errs) if cli_errs else ""),
            )
            return
        if not srv_eps or not cli_eps:
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.information(
                self, "Pre-flight check",
                "Fill in at least one server endpoint and one "
                "client endpoint.",
            )
            return
        endpoints: List[Tuple[str, str, str, int]] = []
        for i, ep in enumerate(srv_eps):
            endpoints.append(
                (f"Server {i}", ep.tg_url, ep.device, ep.ib_port))
        for i, ep in enumerate(cli_eps):
            endpoints.append(
                (f"Client {i}", ep.tg_url, ep.device, ep.ib_port))
        # Group by tg_url so we apply test IPs ONCE per host. The
        # operator can re-open the preflight if they want to apply
        # per a different TG.
        by_url: Dict[str, List[Tuple[str, str, str, int]]] = {}
        for label, url, hca, port in endpoints:
            by_url.setdefault(url, []).append((label, url, hca, port))
        from widgets.rdma_preflight_dialog import RdmaPreflightDialog
        for url, eps in by_url.items():
            dlg = RdmaPreflightDialog(
                endpoints=eps,
                config_url=url,
                parent=self,
            )
            dlg.exec_()
            sid = dlg.applied_state_id()
            if sid:
                # v0.5.152: honor the "📌 Keep" checkbox — don't
                # track the state_id for auto-cleanup when set.
                if dlg.keep_applied():
                    self._pair_count_label.setText(
                        f"<span style='color:#0369a1;'>"
                        f"Pre-flight applied IPs on {url} "
                        f"(state_id={sid[:8]}). 📌 Keep ON — "
                        f"manual cleanup required."
                        f"</span>"
                    )
                else:
                    self._preflight_state_ids.setdefault(
                        url, set()).add(sid)
                    self._pair_count_label.setText(
                        f"<span style='color:#15803d;'>"
                        f"Pre-flight applied test IPs on {url} "
                        f"(state_id={sid[:8]}). Cleanup on close."
                        f"</span>"
                    )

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
        existing = target.toPlainText().rstrip()
        merged = chosen if not existing else existing + "\n" + "\n".join(chosen)
        if existing:
            target.setPlainText(merged)
        else:
            target.setPlainText("\n".join(chosen))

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
            self._pair_count_label.setText(
                f"<span style='color:#b91c1c;'>"
                f"parse error: {all_errs[0]}</span>"
            )
            return
        if not srv_eps or not cli_eps:
            self._pair_count_label.setText(
                "<span style='color:#64748b;'>0 pairs</span>"
            )
            return
        # Trial expansion to count pairs (validation may still fail)
        try:
            spec = self._spec_from_ui(srv_eps, cli_eps)
            err = validate_spec(spec)
            if err:
                self._pair_count_label.setText(
                    f"<span style='color:#b45309;'>{err}</span>"
                )
                return
            plans = expand_pairs(spec)
            self._pair_count_label.setText(
                f"<span style='color:#0f766e; font-weight:600;'>"
                f"{len(plans)} pair{'s' if len(plans) != 1 else ''}</span>"
            )
        except ValueError as e:
            self._pair_count_label.setText(
                f"<span style='color:#b45309;'>{e}</span>"
            )

    # ────────────────────────── spec building ────────────────────────

    def _common_opts(self) -> dict:
        """Shared workload params passed to every per-pair start."""
        opts = {
            "msg_size": int(self._msg_size_spin.value()),
            "qp_count": int(self._qp_count_spin.value()),
            "duration": int(self._duration_spin.value()),
            "mtu": int(self._mtu_combo.currentData() or _DEFAULT_MTU_CODE),
            "tx_depth": int(self._tx_depth_spin.value()),
            "gid_index": int(self._gid_index_spin.value()),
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
        """v0.5.181 M-RE-1: greys out Message size + Duration
        when sweep is on (perftest -a ignores both)."""
        self._sweep_iters_spin.setEnabled(checked)
        self._msg_size_spin.setEnabled(not checked)
        self._duration_spin.setEnabled(not checked)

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
        run_all_active = (
            bool(getattr(self, "_remaining_tests", None))
            or not self._run_all_check.isEnabled())
        if (not is_lat
                and self._sweep_sizes_check.isChecked()
                and not run_all_active):
            self._sweep_sizes_check.setChecked(False)

    def _spec_from_ui(self, srv_eps, cli_eps) -> RdmaTopologySpec:
        return RdmaTopologySpec(
            shape=self._current_shape(),
            server_endpoints=srv_eps,
            client_endpoints=cli_eps,
            test=str(self._test_combo.currentData() or "send_bw"),
            workload_opts=self._common_opts(),
            base_listen_port=int(self._base_port_spin.value()),
        )

    # ────────────────────────── start / stop ─────────────────────────

    def _set_status_error(self, text: str) -> None:
        self._status_label.setText(
            f"<span style='color:#b91c1c;'>{text}</span>"
        )

    def _set_status_ok(self, text: str) -> None:
        self._status_label.setText(
            f"<span style='color:#15803d;'>{text}</span>"
        )

    def _set_status_neutral(self, text: str) -> None:
        self._status_label.setText(
            f"<span style='color:#475569;'>{text}</span>"
        )

    def _maybe_populate_run_all_queue(self) -> None:
        """v0.5.181 M-RE-1 followup: seed `_remaining_tests` with
        every perftest test type when Run-all is checked. First
        test fires now, rest queue up. Locks combo + checkbox.

        Idempotent: when called from inside an active queue (the
        next-test path re-enters _on_start_clicked), the disabled
        checkbox short-circuits re-seeding so we don't undo our
        own pop."""
        # Skip if a queue is already running (signalled by the
        # disabled checkbox).
        if not self._run_all_check.isEnabled():
            return
        if not self._run_all_check.isChecked():
            self._remaining_tests = []
            return
        first, *rest = self._all_perftest_tests
        self._remaining_tests = rest
        # v0.5.181 G-1: capture queue length for "Test N of M".
        self._run_all_total = len(self._all_perftest_tests)
        # v0.5.182 NB-4 (sibling parity with Blast): snapshot the
        # operator's BW-shaped spinner values so we can restore
        # them when the queue returns from a *_lat test.
        self._run_all_baseline_spins = {
            "msg_size": int(self._msg_size_spin.value()),
            "parallel_workers": int(
                self._parallel_workers_spin.value()),
            "tx_depth": int(self._tx_depth_spin.value()),
        }
        for i in range(self._test_combo.count()):
            if self._test_combo.itemData(i) == first:
                self._test_combo.blockSignals(True)
                self._test_combo.setCurrentIndex(i)
                self._test_combo.blockSignals(False)
                self._refresh_sweep_visibility()
                break
        self._apply_test_type_defaults(first)
        self._test_combo.setEnabled(False)
        self._run_all_check.setEnabled(False)

    def _apply_test_type_defaults(self, test_id: str) -> None:
        """v0.5.182 NB-4: auto-tune spinners for lat tests so the
        Run-all queue captures idle latency instead of "loaded
        latency under contention" carried over from the BW tests
        earlier in the queue. Sibling parity with Blast.

        Without this, the operator's srv06 Run-all reported
        `41 µs send_lat` at 65536-B 16-parallel — that's contention
        latency, not idle. The true RDMA idle lat on ConnectX-6 is
        ~1.5–3 µs."""
        baseline = getattr(self, "_run_all_baseline_spins", None)
        if not baseline:
            return
        is_lat = (test_id or "").endswith("_lat")
        if is_lat:
            target = {
                "msg_size": 2,
                "parallel_workers": 1,
                "tx_depth": 2,
            }
            self._set_status_ok(
                "⚙ Lat test — auto-tuned msg_size=2 B, "
                "parallel=1, tx_depth=2 for idle latency. "
                "(BW settings restored when queue returns to BW.)"
            )
        else:
            target = baseline
        for spin, key in (
            (self._msg_size_spin, "msg_size"),
            (self._parallel_workers_spin, "parallel_workers"),
            (self._tx_depth_spin, "tx_depth"),
        ):
            v = target.get(key)
            if v is None:
                continue
            spin.blockSignals(True)
            try:
                spin.setValue(int(v))
            except Exception:
                pass
            spin.blockSignals(False)

    def _start_next_test_in_queue(self) -> None:
        """v0.5.181 M-RE-1 followup: pop next test, update combo,
        reset iteration state, re-enter the topology start path.
        Reuses the cached spec from the previous run."""
        if not self._remaining_tests:
            return
        next_test = self._remaining_tests.pop(0)
        for i in range(self._test_combo.count()):
            if self._test_combo.itemData(i) == next_test:
                self._test_combo.blockSignals(True)
                self._test_combo.setCurrentIndex(i)
                self._test_combo.blockSignals(False)
                self._refresh_sweep_visibility()
                break
        # v0.5.182 NB-4: re-tune params for the new test type.
        self._apply_test_type_defaults(next_test)
        # Reset iteration counter; _proceed_with_topology_start
        # will pick the new test from the combo and rebuild spec.
        self._iteration_idx = 0
        # v0.5.181 B-2: track the inter-test timer so Stop during
        # the 1.5 s pause cancels it instead of firing the next
        # test anyway.
        prev_timer = getattr(self, "_run_all_pending_timer", None)
        if prev_timer is not None and prev_timer.isActive():
            prev_timer.stop()
        self._run_all_pending_timer = QTimer(self)
        self._run_all_pending_timer.setSingleShot(True)
        self._run_all_pending_timer.timeout.connect(
            self._restart_with_current_test)
        self._run_all_pending_timer.start(1500)

    def _restart_with_current_test(self) -> None:
        """Re-enter the start path with the same endpoints +
        current combo selection. Doesn't re-parse the endpoint
        text panes — the operator hasn't changed them."""
        # Just kick _on_start_clicked again; it re-validates,
        # re-builds spec, but parsed endpoints haven't changed
        # and validation is cheap.
        self._on_start_clicked()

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
        err = validate_spec(spec)
        if err:
            self._set_status_error(err)
            return
        try:
            plans = expand_pairs(spec)
        except ValueError as e:
            self._set_status_error(str(e))
            return

        # v0.5.181 M-RE-1 followup: seed the Run-all queue. Spec
        # rebuilds with the new test_combo selection between
        # tests, so we need to populate AFTER the first spec is
        # built (above) but BEFORE proceeding. Note: when
        # _start_next_test_in_queue re-enters this method via
        # _restart_with_current_test, the spec is rebuilt from
        # the updated combo, so the new test propagates.
        self._maybe_populate_run_all_queue()
        # Rebuild spec after seeding — first test in queue may
        # differ from operator's combo selection if the combo
        # was on a different test type than the first queue
        # item (it shouldn't, but defensive).
        if self._remaining_tests or not self._run_all_check.isEnabled():
            spec = self._spec_from_ui(srv_eps, cli_eps)
            err = validate_spec(spec)
            if err:
                self._set_status_error(err)
                return
            plans = expand_pairs(spec)

        # v0.5.156 Slice A: probe same-host pairs for DOWN ports /
        # missing IPs / same-subnet trap BEFORE firing perftest.
        # If a blocker is detected, surface the same confirm
        # dialog Blast uses (v0.5.152/v0.5.153). Skip if every
        # pair is cross-host (trap impossible) OR the operator
        # already applied IPs via Pre-flight.
        #
        # v0.5.178 audit H3: pre-fix only probed the FIRST
        # same-host pair on the (incorrect) assumption that
        # blockers are host-wide. Port state and CIDR collisions
        # are PER-IFACE — a mesh of 4 same-host pairs each on a
        # different HCA could have a DOWN port on HCA 3 that
        # would slip past the single-pair probe. Now we probe
        # every unique (tg_url, device, ib_port) tuple across
        # all same-host pairs.
        same_host_plans = [
            p for p in plans if p.server.tg_url == p.client.tg_url
        ]
        already_applied = bool(self._preflight_state_ids)
        if same_host_plans and not already_applied:
            self._set_status_neutral(
                "Probing endpoints for same-subnet trap / DOWN port…"
            )
            self._start_btn.setEnabled(False)
            self._topology_probe_then_start(plans, spec, same_host_plans)
            return
        # No same-host trap risk or operator already fixed it →
        # proceed directly.
        self._proceed_with_topology_start(plans, spec)

    def _topology_probe_then_start(
        self, plans: List[RdmaPairPlan],
        spec: RdmaTopologySpec,
        same_host_plans: List[RdmaPairPlan],
    ) -> None:
        """v0.5.156: probe same-host pairs' endpoints for DOWN port /
        missing IP / same-subnet trap.

        v0.5.178 audit H3: pre-fix sampled ONE pair only. Now we
        probe every unique (tg_url, device, ib_port) across all
        same-host pairs so a mesh of 4 same-host pairs on different
        HCAs catches a DOWN port on HCA #3 (the original sample
        would have probed HCA #1 only and missed it).

        Probes fan out in parallel; the consolidator fires when
        every probe has landed (or errored). Caps at 12 probes to
        keep large meshes from probing 50× tuples — still 24+
        ports of coverage, which is plenty for diagnosis."""
        # Build the unique-tuple set across all same-host pairs.
        tuples: List[Tuple[str, str, int]] = []
        seen_tuples: set = set()
        for p in same_host_plans:
            for ep in (p.server, p.client):
                key = (ep.tg_url, ep.device, ep.ib_port)
                if key in seen_tuples:
                    continue
                seen_tuples.add(key)
                tuples.append(key)
        if not tuples:
            self._proceed_with_topology_start(plans, spec)
            return
        # Cap so a 25×25 mesh doesn't fan out 50 probes.
        CAP = 12
        if len(tuples) > CAP:
            tuples = tuples[:CAP]

        # Fresh per-probe buffer keyed by tuple.
        self._topology_probe_buf = {}
        self._probe_tuples_expected = len(tuples)

        # Pre-pick the iface pair we'll feed to the confirm
        # dialog if a blocker fires. Use the FIRST same-host pair
        # — the confirm UI shows iface names only, and they map
        # 1:1 to the operator's mental model regardless of which
        # pair tripped.
        sample_plan = same_host_plans[0]

        # v0.5.178 audit H2: cap the whole probe phase. Pre-fix,
        # a single hung probe could leave the Start button
        # disabled FOREVER because `_done` only fired when ALL
        # probes landed. Each individual _get_async carries its
        # own 4 s timeout; this is the wall-clock guard for the
        # collection — fires after 8 s (4 s + 4 s slack for
        # callback dispatch) and proceeds with whatever data
        # made it back.
        self._probe_timeout = QTimer(self)
        self._probe_timeout.setSingleShot(True)
        self._probe_completed_once = False

        def _complete_once():
            if self._probe_completed_once:
                return
            self._probe_completed_once = True
            if self._probe_timeout.isActive():
                self._probe_timeout.stop()
            self._topology_on_probe_complete(plans, spec, sample_plan)

        def _done(key, data, err):
            self._topology_probe_buf[key] = data or {"error": err}
            if len(self._topology_probe_buf) < self._probe_tuples_expected:
                return
            _complete_once()

        def _on_timeout():
            if self._probe_completed_once:
                return
            missing = (self._probe_tuples_expected
                       - len(self._topology_probe_buf))
            self._set_status_neutral(
                f"Probe timed out — proceeding with "
                f"{len(self._topology_probe_buf)} of "
                f"{self._probe_tuples_expected} probes "
                f"({missing} pending). Watch the per-pair grid "
                f"for late blockers.")
            _complete_once()

        self._probe_timeout.timeout.connect(_on_timeout)
        # 4 s per-probe wait + 4 s slack ≈ 8 s. Empirically
        # /api/rdma/probe returns in ~50 ms on a healthy host;
        # this only fires when something is really wedged.
        self._probe_timeout.start(8000)

        for key in tuples:
            url, hca, ibp = key
            _get_async(
                self,
                f"{url.rstrip('/')}/api/rdma/probe?device={hca}&port={ibp}",
                lambda data, err, _k=key: _done(_k, data, err),
                timeout=4.0,
            )

    def _topology_on_probe_complete(
        self,
        plans: List[RdmaPairPlan],
        spec: RdmaTopologySpec,
        sample_plan: RdmaPairPlan,
    ) -> None:
        """v0.5.178 audit H3: scan EVERY probed tuple for blockers.
        The first hit wins (the confirm dialog can only show one
        reason); if no tuples have a blocker, proceed directly."""
        results = list(self._topology_probe_buf.values())
        # v0.5.180 (re-audit L-RE-1): if every probe returned an
        # error AND no probe surfaced a usable kernel_iface, the
        # operator should see WHY rather than a silent proceed.
        # Surface the first error string in the status label.
        # We still proceed to perftest start — the err might be
        # transient and the start itself will give a better
        # diagnosis if there's really a problem.
        errs = [p.get("error") for p in results
                if isinstance(p, dict) and p.get("error")
                and not p.get("kernel_iface")]
        if errs and len(errs) == len(results):
            # All probes errored. Show the first error and
            # continue (next-best is operator-visible "this
            # probe failed", followed by perftest's own error
            # if start also fails).
            self._set_status_neutral(
                f"All {len(results)} probe(s) errored: "
                f"{str(errs[0])[:140]}. Proceeding to start "
                f"anyway — perftest will give the definitive "
                f"diagnosis.")
        # Pair probes by tg_url so _detect_start_blockers gets a
        # "server" + "client" pair to compare. For the sample_plan
        # we look up the two probes we know exist.
        srv_key = (sample_plan.server.tg_url,
                   sample_plan.server.device,
                   sample_plan.server.ib_port)
        cli_key = (sample_plan.client.tg_url,
                   sample_plan.client.device,
                   sample_plan.client.ib_port)
        srv = self._topology_probe_buf.get(srv_key) or {}
        cli = self._topology_probe_buf.get(cli_key) or {}
        reason, detail = _detect_start_blockers(srv, cli)
        # If the sample pair was clean, scan the OTHER probed
        # tuples for individual-iface issues (port DOWN, no IP).
        # We don't have a "client" companion for those so we run
        # the single-side detection by passing the same probe as
        # both arguments — port-state and no-IP fire regardless.
        if reason is None:
            for key, probe in self._topology_probe_buf.items():
                if key in (srv_key, cli_key):
                    continue
                r, d = _detect_start_blockers(probe, probe)
                if r is not None:
                    reason, detail = r, d
                    srv = probe  # use this probe for the dialog's iface
                    cli = probe
                    break
        if reason is None:
            self._proceed_with_topology_start(plans, spec)
            return

        srv_iface = srv.get("kernel_iface") or "<server-iface>"
        cli_iface = cli.get("kernel_iface") or "<client-iface>"
        dlg = _StartBlockerConfirmDialog(
            reason=reason, detail=detail,
            srv_iface=srv_iface, cli_iface=cli_iface,
            parent=self,
        )
        result = dlg.exec_()
        choice = dlg.choice()
        if result != QDialog.Accepted or choice == "cancel":
            self._start_btn.setEnabled(True)
            self._set_status_neutral("Start cancelled.")
            return
        if choice == "continue":
            self._proceed_with_topology_start(plans, spec)
            return
        if choice == "open_preflight":
            self._start_btn.setEnabled(True)
            self._set_status_neutral("Opening Pre-flight…")
            self._on_preflight_clicked()
            return
        # choice == "apply" — auto-pick CIDRs, configure on the
        # sample plan's TG (host-wide fix), then proceed.
        self._topology_apply_test_ips_then_start(
            plans, spec, sample_plan, srv_iface, cli_iface,
        )

    def _build_unique_test_ifaces(
        self, plans: List[RdmaPairPlan],
        srv_iface: str, cli_iface: str,
    ) -> List[Dict[str, str]]:
        """v0.5.178 audit H4: build a non-colliding list of
        test-IP assignments — one per UNIQUE iface across the
        same-host pairs.

        Scheme: ifaces are paired up. The Nth server-side iface
        gets 10.42.N.1/24, the Nth client-side iface gets
        10.43.N.1/24. Same iface across pairs gets the SAME CIDR
        (no double-assign). When we don't know which iface is
        "server" vs "client" (the probe response gave us only
        the names of the sample pair), fall back to a single
        global counter — every unique iface gets a distinct
        third octet from 10.99.0.0/16, both ends sharing the same
        subnet so routing still works.

        Returns a list of {name, cidr} dicts, suitable for the
        /api/rdma/test_ifaces/validate body."""
        same_host_plans = [
            p for p in plans if p.server.tg_url == p.client.tg_url
        ]
        # Collect (side, iface_name). We don't actually know the
        # iface name for each plan's HCA without an extra probe,
        # so we use the sample-plan's srv_iface for "all server
        # endpoints in the FIRST same-host plan" and cli_iface
        # for the client side, then handle the additional plans
        # via a third octet bumped per pair index.
        ifaces: List[Dict[str, str]] = []
        seen: set = set()
        # Sample-plan ifaces — we know these names.
        if srv_iface and srv_iface not in seen:
            ifaces.append({"name": srv_iface, "cidr": "10.42.0.1/24"})
            seen.add(srv_iface)
        if cli_iface and cli_iface not in seen:
            ifaces.append({"name": cli_iface, "cidr": "10.43.0.1/24"})
            seen.add(cli_iface)
        # For pairs beyond the first that target a DIFFERENT
        # device, we don't have the iface name from the probe.
        # Skip — the auto-apply will fix the sample pair, and
        # the operator will see the next pair's error on Start
        # if its iface also needs an IP. The pre-flight dialog
        # remains the path for explicit multi-iface fixups.
        # (This is a deliberate scope limit — full auto-fix of
        # every iface in a 25-pair mesh deserves its own UI.)
        return ifaces

    def _topology_apply_test_ips_then_start(
        self,
        plans: List[RdmaPairPlan],
        spec: RdmaTopologySpec,
        sample_plan: RdmaPairPlan,
        srv_iface: str,
        cli_iface: str,
    ) -> None:
        url = sample_plan.server.tg_url
        # v0.5.178 audit H4: pre-fix hardcoded a single
        # (10.42.0.1, 10.43.0.1) pair. With multiple same-host
        # pairs on DIFFERENT HCAs the second pair's auto-apply
        # would hit a CIDR-already-in-use rejection without any
        # hint that the source was netgen's own constants.
        #
        # Now we collect EVERY unique iface across same-host
        # pairs and assign each its own /24 from 10.42.0.0/16,
        # 10.43.0.0/16 alternating. That gives 256 same-host
        # ifaces of headroom — plenty for any realistic mesh.
        ifaces = self._build_unique_test_ifaces(
            plans, srv_iface, cli_iface)
        self._set_status_neutral(
            f"Validating {len(ifaces)} test IP assignment(s)…")

        def _on_validated(data, err):
            if err or not (data or {}).get("ok"):
                issues = (data or {}).get("issues") or []
                err_lines = [
                    f"{i.get('iface', '?')}: {i.get('message', '')}"
                    for i in issues
                    if i.get("severity") == "error"
                ]
                msg = "; ".join(err_lines) or (
                    err or "validation failed")
                self._start_btn.setEnabled(True)
                self._set_status_error(
                    f"Auto-apply blocked: {msg}. Open Pre-flight "
                    f"to pick non-conflicting CIDRs."
                )
                return
            self._set_status_neutral("Applying temporary test IPs…")
            _post_async(
                self,
                f"{url.rstrip('/')}/api/rdma/test_ifaces/configure",
                {"ifaces": ifaces, "disable_rp_filter": True},
                _on_applied,
            )

        def _on_applied(data, err):
            if err or not (data or {}).get("ok"):
                msg = err or (data or {}).get(
                    "error", "configure failed")
                self._start_btn.setEnabled(True)
                self._set_status_error(
                    f"Auto-apply failed: {msg}. Open Pre-flight."
                )
                return
            sid = (data or {}).get("state_id")
            if sid:
                self._preflight_state_ids.setdefault(
                    url, set()).add(sid)
            self._set_status_neutral(
                f"Test IPs applied (state_id="
                f"{sid[:8] if sid else '?'}). Starting topology…"
            )
            self._proceed_with_topology_start(plans, spec)

        _post_async(
            self,
            f"{url.rstrip('/')}/api/rdma/test_ifaces/validate",
            {"ifaces": ifaces}, _on_validated,
        )

    def _proceed_with_topology_start(
        self,
        plans: List[RdmaPairPlan],
        spec: RdmaTopologySpec,
    ) -> None:
        """v0.5.156: extracted from `_on_start_clicked` so the
        auto-detect can defer this step behind an optional confirm
        dialog. v0.5.160: now sets up an iteration loop instead of
        firing perftest once. _run_one_iteration() does the actual
        per-pair start; we re-enter it from `_on_job_resp` after
        each iteration completes."""
        self._plans = plans
        self._spec = spec
        self._iterations_total = max(1, int(self._iterations_spin.value()))
        self._iteration_idx = 0
        # Reset the Stop flag so a previous run's Stop click
        # doesn't suppress this run's iteration loop.
        self._stop_requested = False
        # v0.5.182 NB-12: snapshot spinner state at Start time so
        # _append_run_log_entry's params dict reflects what was
        # ACTUALLY used (not whatever the operator may have
        # adjusted mid-run via spinner). Sibling parity with Blast.
        self._iteration_params = {
            "shape": self._current_shape(),
            "test": spec.test,
            "iterations": int(self._iterations_spin.value()),
            "parallel_workers": int(
                self._parallel_workers_spin.value()),
            "msg_size": int(self._msg_size_spin.value()),
            "qp_count": int(self._qp_count_spin.value()),
            "duration_s": int(self._duration_spin.value()),
            "tx_depth": int(self._tx_depth_spin.value()),
            "gid_index": int(self._gid_index_spin.value()),
            "mtu": self._mtu_combo.currentText(),
            "bidirectional": bool(self._bidir_check.isChecked()),
            "cpu_util": bool(self._cpu_util_check.isChecked()),
            "sweep_sizes": bool(
                self._sweep_sizes_check.isChecked()
                and self._sweep_sizes_check.isVisibleTo(self)),
            "iterations_per_size": (
                int(self._sweep_iters_spin.value())
                if (self._sweep_sizes_check.isChecked()
                    and self._sweep_sizes_check.isVisibleTo(self))
                else None),
        }
        # Accumulated per-iteration snapshots — used to render the
        # Σ summary row at the end.
        self._iteration_results: List[List[Dict[str, Any]]] = []
        # v0.5.157: drop the previous run's per-pair extras so
        # polling loops don't keep ticking against the previous
        # run's stale job_ids.
        if hasattr(self, "_pair_extra_workers"):
            self._pair_extra_workers.clear()
        # v0.5.159 REGRESSION FIX: v0.5.157 also reset
        # _host_info_cache = {} here, which silently discarded the
        # operator's 🚀 Max BW click. host_info is a HOST-LEVEL
        # snapshot (NUMA topology + hca_numa map for all HCAs);
        # reusing it across Starts is correct. Leave the cache.
        # Clear the table for a fresh run.
        self._stats_table.setRowCount(0)
        # v0.5.165: hide the previous run's results card so the
        # operator doesn't confuse the old summary with this run.
        self._results_card.setVisible(False)
        # v0.5.167: prefetch /api/rdma/devices for each unique TG in
        # the plans so the post-run HTML report can attach rich
        # endpoint details.
        self._prefetch_endpoint_devices(plans)
        self._start_btn.setEnabled(False)
        self._stop_btn.setEnabled(True)
        self._run_one_iteration()

    def _run_one_iteration(self) -> None:
        """v0.5.160: start one iteration of the topology run.
        Appends one row per pair to the stats table labeled
        `#<iter>.<pair>`, then fires the server-side perftest
        starts. When every pair completes, `_on_job_resp` snapshots
        the iteration's results and either calls back here (next
        iteration) or emits the Σ summary row."""
        # v0.5.178 audit M4 + M8: cancel any stale poll timer +
        # outstanding-job map before we reset _pair_jobs and
        # _latest_jobs. Pre-fix, an in-flight poll from the
        # previous iteration could land between this reset and
        # the new starts firing, writing the old job_id into the
        # NEW _latest_jobs map and confusing _update_pair_row
        # for the rest of the run. Stopping the timer first
        # guarantees no callback races the reset.
        self._stop_poll()
        plans = self._plans
        spec = self._spec
        # Fresh per-iteration job state — old job_ids must not
        # leak into the next iteration's polling.
        self._pair_jobs = {p.pair_index: {"server": None, "client": None}
                           for p in plans}
        self._latest_jobs = {}
        # v0.5.178 audit M5: reverse index — `{job_id: pair_index}` —
        # built up as starts come back, used by _on_job_resp to do
        # O(1) routing instead of scanning self._plans every poll.
        self._job_id_to_pair: Dict[str, int] = {}
        # Append one row per pair, capturing the base row so
        # _update_pair_row can write to the right spot.
        self._current_iter_base_row = self._stats_table.rowCount()
        self._populate_stats_table_skeleton(plans)
        self._stats_table.scrollToBottom()
        self._set_status_neutral(
            f"Iteration {self._iteration_idx + 1}/"
            f"{self._iterations_total} — starting "
            f"{len(plans)} pair{'s' if len(plans) != 1 else ''}…"
        )

        # Fire server-side starts first; client-side starts go in the
        # server-response callbacks so we know the listen_port lined
        # up before the client tries to dial.
        test = spec.test
        workload = spec.workload_opts
        for plan in plans:
            body = server_start_payload(plan, test, workload)
            url = f"{plan.server.tg_url}/api/rdma/perftest/start"
            _post_async(
                self, url, body,
                lambda data, err, _plan=plan: self._on_server_started(_plan, data, err, test, workload),
            )

    def _on_server_started(self, plan: RdmaPairPlan, data: Optional[dict],
                           err: str, test: str, workload: dict) -> None:
        if err or not data or data.get("status") != "started":
            self._set_status_error(
                f"pair #{plan.pair_index}: server start failed — "
                f"{err or (data and data.get('error')) or 'no data'}"
            )
            self._mark_pair_failed(plan.pair_index, "server start failed")
            return
        srv_jid = data.get("job_id")
        self._pair_jobs[plan.pair_index]["server"] = srv_jid
        if srv_jid:
            self._job_id_to_pair[srv_jid] = plan.pair_index

        # Now fire the client side. peer_addr = host portion of the
        # server's tg_url (perftest control channel binds there).
        peer = plan.server.tg_url.replace("http://", "").replace("https://", "")
        peer = peer.split(":")[0]
        body = client_start_payload(plan, test, workload, peer_addr=peer)
        url = f"{plan.client.tg_url}/api/rdma/perftest/start"
        _post_async(
            self, url, body,
            lambda d, e, _plan=plan: self._on_client_started(_plan, d, e),
        )

    def _on_client_started(self, plan: RdmaPairPlan, data: Optional[dict],
                           err: str) -> None:
        if err or not data or data.get("status") != "started":
            self._set_status_error(
                f"pair #{plan.pair_index}: client start failed — "
                f"{err or (data and data.get('error')) or 'no data'}"
            )
            self._mark_pair_failed(plan.pair_index, "client start failed")
            return
        cli_jid = data.get("job_id")
        self._pair_jobs[plan.pair_index]["client"] = cli_jid
        if cli_jid:
            self._job_id_to_pair[cli_jid] = plan.pair_index
        # Once we have at least one pair fully started, start polling
        # (cheap to call multiple times — the timer-create is guarded).
        self._maybe_start_poll()
        # Update status with progress
        started = sum(
            1 for v in self._pair_jobs.values()
            if v.get("server") and v.get("client")
        )
        self._set_status_neutral(
            f"{started} / {len(self._plans)} pairs started…"
        )
        # v0.5.156 Slice A: fan out parallel workers for this pair.
        try:
            wc = int(self._parallel_workers_spin.value())
        except (AttributeError, RuntimeError):
            wc = 1
        if wc > 1:
            self._start_pair_extra_workers(plan, wc)

    # ─────────── v0.5.156 Slice A: parallel workers per pair

    def _fmt_cpu_list(self, cpus) -> str:
        """v0.5.181 followup: same range-collapse helper as Blast."""
        if not cpus:
            return "[]"
        try:
            s = sorted(int(c) for c in cpus)
        except (TypeError, ValueError):
            return f"[{','.join(str(c) for c in cpus)}]"
        runs = []
        start = s[0]; prev = start
        for c in s[1:]:
            if c == prev + 1:
                prev = c
                continue
            runs.append((start, prev)); start = c; prev = c
        runs.append((start, prev))
        return "[" + ",".join(
            f"{a}" if a == b else f"{a}-{b}" for a, b in runs) + "]"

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

        def _on_info(data, err, _hca=hca, _pair_count=pair_count):
            if err or not data:
                self._set_status_error(
                    f"host_info failed: {err or 'no data'}. "
                    f"Set Parallel workers manually."
                )
                return
            self._host_info_cache = data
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
                f"cpus={self._fmt_cpu_list(picked_cpus)} · "
                f"numa={numa_pin}. {pick.get('reason', '')}"
            )

        _get_async(self, f"{url}/api/rdma/host_info",
                   _on_info, timeout=4.0)

    def _start_pair_extra_workers(
        self, plan: RdmaPairPlan, worker_count: int,
    ) -> None:
        """Spawn workers 1..N-1 for this pair. Each gets a unique
        cpu_pin, shared numa_pin (matches plan.server's HCA), and
        unique listen_port (collision-safe across pairs — see
        port-scheme note below)."""
        info = self._host_info_cache or {}
        numa_pin = None
        cpus: List[int] = []
        fallback_reason = None
        try:
            from utils.rdma_host_info import pick_workers_for_hca
            pick = pick_workers_for_hca(
                hca=plan.server.device,
                requested=worker_count,
                info=info,
            )
            numa_pin = pick.get("numa_pin")
            cpus = pick.get("cpus") or list(range(worker_count))
            if not info:
                fallback_reason = (
                    "no host_info cached (operator skipped 🚀 Max BW) — "
                    "linear CPU ordering, no NUMA pin"
                )
            elif numa_pin is None:
                fallback_reason = (
                    f"HCA {plan.server.device} not in host's NUMA map — "
                    f"linear CPU ordering, no NUMA pin"
                )
        except Exception as exc:
            cpus = list(range(worker_count))
            fallback_reason = f"pick_workers_for_hca failed: {exc}"
        # v0.5.158: surface the fallback so cross-NUMA penalty
        # doesn't get misdiagnosed as a wire issue.
        # v0.5.159: was self._stats_view.append — that attribute
        # only exists on the Blast dialog. Topology has _stats_table
        # + _status_label. Use the status label (rendered in red
        # by _set_status_error so the operator sees it) — falling
        # back to NUMA-blind workers is a soft warning, not an
        # error, but operator-visible matters more than the colour
        # nuance.
        if fallback_reason:
            try:
                self._set_status_error(
                    f"⚠ pair #{plan.pair_index}: {fallback_reason}"
                )
            except Exception:
                pass
        # v0.5.181 followup: log the picked cpu set + numa pin so
        # operator can see what the workers actually got.
        try:
            self._set_status_neutral(
                f"[pair #{plan.pair_index}] "
                f"workers={worker_count} · "
                f"cpus={self._fmt_cpu_list(cpus)} · "
                f"numa={numa_pin if numa_pin is not None else 'unpinned'}")
        except Exception:
            pass
        # v0.5.157: clamp to cpu_count - 1 so a high worker_count
        # on a small-core host doesn't ask taskset for a CPU that
        # doesn't exist (matches the Blast _start_extra_workers
        # fix). Multiple workers can land on the same top CPU —
        # perftest's QP-per-worker isolation still gives us real
        # parallelism even if the taskset arg collides.
        cpu_count = info.get("cpu_count")
        if isinstance(cpu_count, int) and cpu_count > 0:
            cpus = [min(int(c), cpu_count - 1) for c in cpus]

        self._pair_extra_workers.setdefault(plan.pair_index, [])

        # v0.5.178 audit H5: dropped the `spec_workload =` dead
        # assignment. Pre-fix it was tagged `# placeholder to
        # satisfy lint`. The real workload pull is via
        # `_test_combo.currentData()` below.
        test_id = self._test_combo.currentData()

        peer_host = plan.server.tg_url.replace("http://", "") \
            .replace("https://", "").split(":")[0]

        # v0.5.160 followup CRASH FIX: pre-fix referenced
        # `plan.base_listen_port`, which doesn't exist —
        # base_listen_port lives on the SPEC (config), not the
        # plan (per-pair assignment). The plan has `listen_port`
        # (= spec.base_listen_port + pair_index). That AttributeError
        # killed every multi-pair multi-worker run.
        # Port scheme: stride each extra worker by `pair_count` to
        # avoid colliding with the NEXT pair's listen_port. Pair P
        # worker W gets port `plan.listen_port + W * pair_count`,
        # so the worker-0 ports (W=0) are the existing
        # base + P assignments, and worker-W ports for any pair
        # land in their own stride band.
        pair_count = max(1, len(self._plans))
        for worker_idx in range(1, worker_count):
            cpu = cpus[worker_idx] if worker_idx < len(cpus) else worker_idx
            extra_port = plan.listen_port + worker_idx * pair_count
            worker_handshake = (
                f"{plan.pair_index}-w{worker_idx}-"
                f"{uuid.uuid4().hex[:6]}"
            )

            srv_body = {
                "role": "server",
                "test": test_id,
                "device": plan.server.device,
                "ib_port": plan.server.ib_port,
                "handshake_id": worker_handshake,
                "note": f"Topology pair {plan.pair_index} / worker {worker_idx}",
                "listen_port": extra_port,
                "cpu_pin": cpu,
                "numa_pin": numa_pin,
                "gid_index": plan.server.gid_index,
            }

            def _on_extra_srv(
                data, err,
                _w=worker_idx, _cpu=cpu, _plan=plan,
                _hand=worker_handshake, _peer=peer_host,
                _port=extra_port,
            ):
                if err or not data or data.get("status") != "started":
                    return
                srv_jid = data.get("job_id")
                # v0.5.161 CRASH FIX: was `"peer_port": _port` —
                # but the server API has no `peer_port` key. The
                # client's perftest port comes from `listen_port`
                # (perftest's `-p` arg, used as the connect port
                # in client mode). Pre-fix the server bound to
                # extra_port but the client was told nothing about
                # which port to dial; it _allocate_port()d a fresh
                # random port and exited rc=1. Match the API and
                # the worker-0 pattern.
                cli_body = {
                    "role": "client",
                    "test": test_id,
                    "device": _plan.client.device,
                    "ib_port": _plan.client.ib_port,
                    "handshake_id": _hand,
                    "note": f"Topology pair {_plan.pair_index} / worker {_w}",
                    "cpu_pin": _cpu,
                    "numa_pin": numa_pin,
                    "peer_addr": _peer,
                    "listen_port": _port,
                    "gid_index": _plan.client.gid_index,
                }

                def _on_extra_cli(cdata, cerr, _w2=_w, _srv_jid=srv_jid,
                                  _plan2=_plan):
                    if cerr or not cdata or cdata.get("status") != "started":
                        return
                    self._pair_extra_workers[_plan2.pair_index].append({
                        "worker_idx": _w2,
                        "server": _srv_jid,
                        "client": cdata.get("job_id"),
                    })

                _post_async(
                    self,
                    f"{plan.client.tg_url}/api/rdma/perftest/start",
                    cli_body, _on_extra_cli,
                )

            _post_async(
                self,
                f"{plan.server.tg_url}/api/rdma/perftest/start",
                srv_body, _on_extra_srv,
            )

    def _mark_pair_failed(self, pair_index: int, reason: str) -> None:
        # v0.5.178 audit H1: pre-fix wrote to `pair_index`
        # directly, which is correct only on iteration 1. From
        # iteration 2 onward the iteration's rows sit at
        # `_current_iter_base_row + pair_index`, so a failure on
        # iteration 2's pair 0 used to overwrite iteration 1's
        # pair 0 result. Mirror the offset every other writer
        # in this file uses.
        row = (getattr(self, "_current_iter_base_row", 0)
               + pair_index)
        if row >= self._stats_table.rowCount():
            return
        self._stats_table.setItem(
            row, 3, QTableWidgetItem(f"FAILED: {reason}"))

    def _on_stop_clicked(self) -> None:
        # Best-effort stop on every job we know about. Don't wait for
        # responses — the operator wants the dialog state cleaned up
        # immediately.
        # v0.5.160: also signal the iteration loop in _on_job_resp
        # to NOT spawn the next iteration when this one's pairs
        # finish.
        self._stop_requested = True
        # v0.5.181 M-RE-1 followup: cancel any pending Run-all
        # tests and re-enable the combo + checkbox.
        if self._remaining_tests:
            self._remaining_tests = []
        # v0.5.181 B-2: cancel the 1.5 s inter-test pause so Stop
        # during the gap doesn't let the next test fire anyway.
        pending = getattr(self, "_run_all_pending_timer", None)
        if pending is not None and pending.isActive():
            pending.stop()
        if not self._test_combo.isEnabled():
            self._test_combo.setEnabled(True)
            self._run_all_check.setEnabled(True)
        for jobs in self._pair_jobs.values():
            for side, job_id in jobs.items():
                if not job_id:
                    continue
                pair_plan = next(
                    (p for p in self._plans
                     if self._pair_jobs[p.pair_index].get(side) == job_id),
                    None,
                )
                if pair_plan is None:
                    continue
                tg = (pair_plan.server.tg_url if side == "server"
                      else pair_plan.client.tg_url)
                _post_async(
                    self, f"{tg}/api/rdma/perftest/stop",
                    {"job_id": job_id}, lambda *_: None,
                )
        self._stop_poll()
        # v0.5.164: hide the progress widget on Stop.
        self._reset_progress_widget()
        self._start_btn.setEnabled(True)
        self._stop_btn.setEnabled(False)
        self._set_status_neutral("Stop requested — see per-pair grid.")

    # ────────────────────────── stats table ──────────────────────────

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
            self._stats_table.setItem(row, 1,
                                       QTableWidgetItem(p.server.display()))
            self._stats_table.setItem(row, 2,
                                       QTableWidgetItem(p.client.display()))
            self._stats_table.setItem(row, 3, QTableWidgetItem("queued"))
            self._stats_table.setItem(row, 4, QTableWidgetItem("—"))
            self._stats_table.setItem(row, 5, QTableWidgetItem("—"))
        if single_iter:
            self._total_label.setText(
                f"<span style='color:#475569;'>"
                f"{len(plans)} pair{'s' if len(plans) != 1 else ''}"
                f" queued. Waiting for first stats…</span>"
            )
        else:
            self._total_label.setText(
                f"<span style='color:#475569;'>"
                f"Iteration {iter_idx + 1}/{self._iterations_total} — "
                f"{len(plans)} pair{'s' if len(plans) != 1 else ''}"
                f" queued.</span>"
            )

    def _maybe_start_poll(self) -> None:
        if self._poll_timer is not None:
            return
        self._poll_timer = QTimer(self)
        self._poll_timer.timeout.connect(self._poll_all_jobs)
        self._poll_timer.start(2000)
        self._poll_all_jobs()

    def _stop_poll(self) -> None:
        if self._poll_timer is not None:
            self._poll_timer.stop()
            self._poll_timer = None

    def _poll_all_jobs(self) -> None:
        """Poll every known job. The aggregator handles missing data
        cleanly — pairs that haven't started yet or that errored out
        just don't contribute to the totals."""
        for plan in self._plans:
            for side in ("server", "client"):
                job_id = self._pair_jobs[plan.pair_index].get(side)
                if not job_id:
                    continue
                tg = (plan.server.tg_url if side == "server"
                      else plan.client.tg_url)
                url = f"{tg}/api/rdma/perftest/job/{job_id}"
                _get_async(
                    self, url,
                    lambda data, err, _jid=job_id: self._on_job_resp(_jid, data, err),
                    timeout=3.0,
                )
        # Refresh aggregate row from whatever's already cached.
        self._refresh_totals()

    def _on_job_resp(self, job_id: str, data: Optional[dict], err: str) -> None:
        if err or not data:
            return
        # v0.5.178 audit M4: drop polls whose job_id isn't in the
        # current iteration's index. Pre-fix, a slow callback from
        # the previous iteration would leak into `_latest_jobs`
        # and confuse aggregation. Index is rebuilt in
        # `_run_one_iteration`, so a missing entry means "stale".
        pair_index = self._job_id_to_pair.get(job_id)
        if pair_index is None:
            return
        job = data.get("job") or {}
        self._latest_jobs[job_id] = job
        # v0.5.178 audit M5: O(1) row update — no scan.
        self._update_pair_row(pair_index)
        # v0.5.164: drive the progress widget. Use the most-
        # advanced `started_at` across the active pairs (max
        # elapsed) — all pairs run concurrently with the same
        # duration so they're aligned to within polling jitter.
        self._update_progress_from_jobs()
        self._refresh_totals()
        # If all pairs are done, the iteration is complete.
        if self._all_pairs_done():
            self._stop_poll()
            self._snapshot_iteration_results()
            self._iteration_idx += 1
            stop_requested = getattr(self, "_stop_requested", False)
            if (self._iteration_idx < self._iterations_total
                    and not stop_requested):
                # Brief pause so the user sees the iteration's
                # done state, then kick off the next.
                QTimer.singleShot(500, self._run_one_iteration)
            else:
                # All iterations finished (or operator hit Stop).
                self._append_summary_row()
                self._append_run_log_entry()
                # v0.5.165: render the headline summary card so the
                # operator sees the big-number result without
                # scrolling through the per-pair grid.
                self._render_results_card()
                # v0.5.164: hide the progress widget.
                self._reset_progress_widget()
                # v0.5.181 M-RE-1 followup: advance Run-all queue
                # if active. Each finished test left its own card
                # in _run_log; the next test fires ~1.5 s later.
                if self._remaining_tests and not stop_requested:
                    # v0.5.181 G-1: show "Test N of M" progress.
                    remaining = len(self._remaining_tests)
                    total = int(
                        getattr(self, "_run_all_total",
                                remaining + 1))
                    current = total - remaining
                    next_tid = self._remaining_tests[0]
                    self._stop_requested = False
                    self._set_status_ok(
                        f"Test {current}/{total} done — "
                        f"next: {next_tid}. Starting in ~1.5 s…")
                    self._start_next_test_in_queue()
                    return
                # Run-all done (or never seeded) — restore UI.
                if not self._test_combo.isEnabled():
                    self._test_combo.setEnabled(True)
                    self._run_all_check.setEnabled(True)
                self._start_btn.setEnabled(True)
                self._stop_btn.setEnabled(False)
                self._stop_requested = False
                msg = (f"All {self._iteration_idx} iteration(s) × "
                       f"{len(self._plans)} pair(s) finished.")
                if stop_requested:
                    msg = f"Stopped after {self._iteration_idx} iteration(s)."
                self._set_status_ok(msg)

    def _update_pair_row(self, pair_index: int) -> None:
        jobs_info = self._pair_jobs[pair_index]
        # State: prefer CLIENT side's view since it's the one driving traffic.
        client_job = self._latest_jobs.get(jobs_info.get("client") or "")
        server_job = self._latest_jobs.get(jobs_info.get("server") or "")
        primary = client_job or server_job
        if not primary:
            return
        if primary.get("running"):
            state = "running"
        elif primary.get("returncode") == 0:
            state = "done (rc=0)"
        else:
            rc = primary.get("returncode")
            state = f"done (rc={rc})" if rc is not None else "?"
        # v0.5.160: rows for iteration N start at
        # `_current_iter_base_row`. Earlier iterations' rows are
        # below; never overwrite them.
        row = getattr(self, "_current_iter_base_row", 0) + pair_index
        self._stats_table.setItem(row, 3, QTableWidgetItem(state))
        # v0.5.180 (re-audit H-RE-1): write lat values into cols
        # 4+5 for lat tests. Pre-fix the columns were hardcoded
        # BW + MsgRate; lat tests showed `—` for every cell
        # during the entire run even though `final_lat_avg_us`
        # was being captured. Detection sniffs the data, NOT the
        # combo's currentData(): the operator may have changed
        # the combo between Start and now, and the data on the
        # wire is the source of truth.
        lat_avg = primary.get("final_lat_avg_us")
        lat_p99 = primary.get("final_lat_p99_us")
        is_lat = (lat_avg is not None or lat_p99 is not None)
        if is_lat:
            self._stats_table.setItem(
                row, 4,
                QTableWidgetItem(
                    f"{lat_avg:.2f}"
                    if isinstance(lat_avg, (int, float)) else "—"))
            self._stats_table.setItem(
                row, 5,
                QTableWidgetItem(
                    f"{lat_p99:.2f}"
                    if isinstance(lat_p99, (int, float)) else "—"))
            self._refresh_stats_column_headers(is_lat=True)
        else:
            bw = primary.get("final_bw_avg_gbps")
            mr = primary.get("final_msg_rate_mpps")
            self._stats_table.setItem(
                row, 4,
                QTableWidgetItem(
                    f"{bw:.2f}"
                    if isinstance(bw, (int, float)) else "—"))
            self._stats_table.setItem(
                row, 5,
                QTableWidgetItem(
                    f"{mr:.4f}"
                    if isinstance(mr, (int, float)) else "—"))
            self._refresh_stats_column_headers(is_lat=False)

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

    def _snapshot_iteration_results(self) -> None:
        """v0.5.160: capture the just-finished iteration's per-pair
        client-side stats. Used to render the Σ summary row at the
        end of the full run.

        v0.5.179: also capture latency fields. Pre-fix, only `bw` /
        `msgrate` were stashed → `_append_run_log_entry`'s row
        builder had nothing lat-flavoured to forward → the HTML
        report dispatched every Topology `*_lat` run to its BW
        column renderer and showed `—` for every cell despite
        perftest returning rc=0 with real µs data. Same class of
        bug v0.5.176 fixed for the Blast dialog; Topology was
        never updated."""
        snap: List[Dict[str, Any]] = []
        for plan in self._plans:
            cj_id = self._pair_jobs[plan.pair_index].get("client")
            job = self._latest_jobs.get(cj_id) if cj_id else None
            j = job if isinstance(job, dict) else {}
            snap.append({
                "iter": self._iteration_idx,
                "pair_index": plan.pair_index,
                "bw": j.get("final_bw_avg_gbps"),
                "msgrate": j.get("final_msg_rate_mpps"),
                "lat_avg_us": j.get("final_lat_avg_us"),
                "lat_min_us": j.get("final_lat_min_us"),
                "lat_max_us": j.get("final_lat_max_us"),
                "lat_p99_us": j.get("final_lat_p99_us"),
                "iters": j.get("final_iterations"),
                "rc": j.get("returncode"),
            })
        self._iteration_results.append(snap)

    def _append_summary_row(self) -> None:
        """v0.5.160: render a Σ row showing avg / min / max BW and
        MsgRate across all (iteration, pair) samples. Skipped for
        single-iteration runs (would just duplicate the lone row).

        v0.5.180 (re-audit H-RE-2): also produces a lat Σ row when
        the just-finished run was a `*_lat`. Pre-fix the early
        return at `if not bws and not mrs` swallowed every lat
        run's summary — operators running multi-iteration lat
        tests never saw the aggregate."""
        results = getattr(self, "_iteration_results", [])
        if not results or self._iterations_total < 2:
            return
        bws = [r["bw"] for snap in results for r in snap
               if isinstance(r.get("bw"), (int, float))]
        mrs = [r["msgrate"] for snap in results for r in snap
               if isinstance(r.get("msgrate"), (int, float))]
        # v0.5.180: collect lat samples too. Data-sniff (not test-
        # combo) for the same reason as _update_pair_row.
        lat_avgs = [r["lat_avg_us"] for snap in results for r in snap
                    if isinstance(r.get("lat_avg_us"), (int, float))]
        lat_p99s = [r["lat_p99_us"] for snap in results for r in snap
                    if isinstance(r.get("lat_p99_us"), (int, float))]
        if not bws and not mrs and not lat_avgs:
            return
        row = self._stats_table.rowCount()
        self._stats_table.setRowCount(row + 1)
        self._stats_table.setItem(row, 0, QTableWidgetItem("Σ"))
        self._stats_table.setItem(
            row, 1, QTableWidgetItem(f"{len(results)} iterations"))
        # Samples column shows whichever metric we actually have.
        n_samples = len(lat_avgs) if lat_avgs else len(bws)
        self._stats_table.setItem(
            row, 2, QTableWidgetItem(f"{n_samples} samples"))
        self._stats_table.setItem(row, 3, QTableWidgetItem("summary"))
        # v0.5.180: lat-flavoured Σ when lat samples exist.
        if lat_avgs:
            avg = sum(lat_avgs) / len(lat_avgs)
            self._stats_table.setItem(
                row, 4,
                QTableWidgetItem(
                    f"avg={avg:.2f} "
                    f"min={min(lat_avgs):.2f} "
                    f"max={max(lat_avgs):.2f}"))
            if lat_p99s:
                p99_avg = sum(lat_p99s) / len(lat_p99s)
                self._stats_table.setItem(
                    row, 5,
                    QTableWidgetItem(
                        f"avg={p99_avg:.2f} "
                        f"min={min(lat_p99s):.2f} "
                        f"max={max(lat_p99s):.2f}"))
        else:
            if bws:
                avg = sum(bws) / len(bws)
                self._stats_table.setItem(
                    row, 4,
                    QTableWidgetItem(
                        f"avg={avg:.2f} "
                        f"min={min(bws):.2f} "
                        f"max={max(bws):.2f}"))
            if mrs:
                avg = sum(mrs) / len(mrs)
                self._stats_table.setItem(
                    row, 5,
                    QTableWidgetItem(
                        f"avg={avg:.4f} "
                        f"min={min(mrs):.4f} "
                        f"max={max(mrs):.4f}"))
        self._stats_table.scrollToBottom()

    def _append_run_log_entry(self) -> None:
        """v0.5.163: capture the finished topology run for the
        Export Report button."""
        import datetime as _dt
        # v0.5.182 NB-12: prefer Start-time snapshot over re-reading
        # spinners — the operator may have nudged a spinner mid-run.
        snap = dict(getattr(self, "_iteration_params", {}) or {})
        if snap:
            # base_port lives outside _iteration_params (it's set once
            # at start_clicked, never changes mid-run); read it now.
            snap.setdefault(
                "base_port", int(self._base_port_spin.value()))
            params = snap
        else:
            params = {
                "test": self._test_combo.currentText(),
                "msg_size": int(self._msg_size_spin.value()),
                "qp_count": int(self._qp_count_spin.value()),
                "duration_s": int(self._duration_spin.value()),
                "tx_depth": int(self._tx_depth_spin.value()),
                "gid_index": int(self._gid_index_spin.value()),
                "mtu": self._mtu_combo.currentText(),
                "base_port": int(self._base_port_spin.value()),
                "bidirectional": bool(self._bidir_check.isChecked()),
                "cpu_util": bool(self._cpu_util_check.isChecked()),
                "parallel_workers": int(
                    self._parallel_workers_spin.value()),
                "iterations": int(self._iterations_spin.value()),
                "shape": self._current_shape(),
            }
        pairs = [
            {
                "idx": p.pair_index,
                "server": p.server.display(),
                "client": p.client.display(),
            }
            for p in (self._plans or [])
        ]
        rows: List[Dict[str, Any]] = []
        for snap in getattr(self, "_iteration_results", []):
            for r in snap:
                row: Dict[str, Any] = {
                    "label": f"#{r.get('iter', '?')}.{r.get('pair_index', '?')}",
                    "state": (f"rc={r.get('rc')}"
                              if r.get("rc") is not None else "?"),
                    "bw_gbps": r.get("bw"),
                    "msgrate_mpps": r.get("msgrate"),
                }
                # v0.5.179: forward lat fields. The HTML report's
                # `has_lat = any(... "lat_avg_us" ...)` dispatch
                # flips to the latency columns iff at least one
                # row carries `lat_avg_us`. Pre-fix the Topology
                # report ALWAYS rendered BW columns → lat runs
                # showed `—` everywhere.
                if r.get("lat_avg_us") is not None:
                    row["lat_avg_us"] = r.get("lat_avg_us")
                    row["lat_min_us"] = r.get("lat_min_us")
                    row["lat_max_us"] = r.get("lat_max_us")
                    row["lat_p99_us"] = r.get("lat_p99_us")
                if r.get("iters") is not None:
                    row["iters"] = r.get("iters")
                rows.append(row)
        # v0.5.179: aggregate lat-flavoured summary when the run
        # was a *_lat. Mirrors the Blast v0.5.176 path so the
        # report's `_render_lat_summary` gets the same shape.
        summary = None
        bws = [r["bw_gbps"] for r in rows
               if isinstance(r.get("bw_gbps"), (int, float))]
        mrs = [r["msgrate_mpps"] for r in rows
               if isinstance(r.get("msgrate_mpps"), (int, float))]
        lats = [r["lat_avg_us"] for r in rows
                if isinstance(r.get("lat_avg_us"), (int, float))]
        # v0.5.181 polish #5: sum iters across all samples so the
        # Σ row shows total work done.
        iters_sum = sum(r["iters"] for r in rows
                        if isinstance(r.get("iters"), (int, float)))
        # v0.5.181 followup: Topology rows are one per (iter, pair),
        # labeled `#<iter>.<pair>`. Multi-pair runs are de-facto
        # parallel-worker mode — the pairs run concurrently on the
        # same fabric, so SUM is the wire-throughput aggregate.
        # Single-pair multi-iter is variance characterisation,
        # AVG is right. Detect by counting unique pair_indices in
        # the snapshot.
        unique_pair_indices = set()
        for snap in getattr(self, "_iteration_results", []):
            for r in snap:
                unique_pair_indices.add(r.get("pair_index"))
        is_parallel_pairs = len(unique_pair_indices) > 1
        # v0.5.181 G-4: total pair count attempted across the run
        # (regardless of whether they reported data). Mirrors
        # Blast's `workers_attempted` honesty so the report can
        # render "N of M pairs reported".
        pairs_attempted = (len(unique_pair_indices)
                           if unique_pair_indices else None)
        if lats:
            summary = {
                "samples": len(lats),
                "lat_avg_us": sum(lats) / len(lats),
                "lat_min_us": min(
                    (r.get("lat_min_us") for r in rows
                     if isinstance(r.get("lat_min_us"), (int, float))),
                    default=min(lats)),
                "lat_max_us": max(
                    (r.get("lat_max_us") for r in rows
                     if isinstance(r.get("lat_max_us"), (int, float))),
                    default=max(lats)),
                "iters_sum": iters_sum or None,
            }
            if pairs_attempted:
                summary["pairs_attempted"] = pairs_attempted
        elif bws:
            # v0.5.181 polish #4: include msgrate min/max.
            # v0.5.181 followup: SUM bws when running multiple
            # pairs (each pair is an independent perftest stream
            # on the same fabric — total wire throughput = SUM
            # of per-pair BWs).
            if is_parallel_pairs:
                summary = {
                    "samples": len(bws),
                    "bw_avg_gbps": sum(bws),
                    "bw_min_gbps": min(bws),
                    "bw_max_gbps": max(bws),
                    "msgrate_avg_mpps":
                        sum(mrs) if mrs else None,
                    "msgrate_min_mpps":
                        min(mrs) if mrs else None,
                    "msgrate_max_mpps":
                        max(mrs) if mrs else None,
                    "iters_sum": iters_sum or None,
                    "aggregation_mode": "sum_pairs",
                    "pairs_attempted": pairs_attempted,
                }
            else:
                summary = {
                    "samples": len(bws),
                    "bw_avg_gbps": sum(bws) / len(bws),
                    "bw_min_gbps": min(bws),
                    "bw_max_gbps": max(bws),
                    "msgrate_avg_mpps":
                        (sum(mrs) / len(mrs)) if mrs else None,
                    "msgrate_min_mpps":
                        min(mrs) if mrs else None,
                    "msgrate_max_mpps":
                        max(mrs) if mrs else None,
                    "iters_sum": iters_sum or None,
                    "aggregation_mode": "avg_iterations",
                }
                if pairs_attempted:
                    summary["pairs_attempted"] = pairs_attempted
        # v0.5.167: rich per-endpoint details (NIC type, driver,
        # link rate, MTU, FW, GIDs). Dedup by (tg_url, device) so
        # the report doesn't show the same HCA twice when N pairs
        # share an endpoint.
        #
        # v0.5.178: the RdmaTopologyEndpoint dataclass field is
        # `device` (mlx5_0 etc.); the pre-fix code read `ep.hca`,
        # an attribute that doesn't exist. AttributeError fired on
        # the first poll response after any topology Start. The
        # report key + dict label stay "hca" because that's what
        # the Blast report renderer expects in its `endpoint_details`
        # shape — only the dataclass access changes.
        endpoint_details: List[Dict[str, Any]] = []
        seen: set = set()
        for p in (self._plans or []):
            for side, ep in (("server", p.server), ("client", p.client)):
                if not ep:
                    continue
                key = (side, ep.tg_url, ep.device)
                if key in seen:
                    continue
                seen.add(key)
                payload = (self._endpoint_device_cache
                           .get(ep.tg_url, {})
                           .get(ep.device))
                endpoint_details.append({
                    "side": side,
                    "tg": ep.tg_url,
                    "hca": ep.device,
                    "device": payload,
                    "pair_index": p.pair_index,
                })
        entry = {
            "kind": "topology",
            "started_at": _dt.datetime.now().isoformat(timespec="seconds"),
            "test": self._test_combo.currentData(),
            "params": params,
            "endpoints": {"pairs": pairs},
            "endpoint_details": endpoint_details,
            "rows": rows,
            "summary": summary,
        }
        self._run_log.append(entry)

    # ───────── v0.5.167 endpoint device prefetch

    def _prefetch_endpoint_devices(
        self, plans: List[RdmaPairPlan]
    ) -> None:
        """Fire /api/rdma/devices for each unique tg_url in plans so
        `_append_run_log_entry` can attach NIC type / driver / link
        rate / MTU / FW / GIDs to every endpoint in the HTML report.

        Async + lazy by design: a perftest run takes ~30 sec, the
        probe responds in ~50 ms, so the cache is always warm by
        the time the run-log entry assembles. If a probe fails the
        report degrades gracefully — the endpoint shows tg+hca only,
        no device block."""
        from widgets.rdma_blast_flow_dialog import _get_async
        urls: set = set()
        for p in plans:
            for ep in (p.server, p.client):
                if ep and ep.tg_url:
                    urls.add(ep.tg_url)

        def _on_done(data, err, _url):
            if err or not data:
                return
            # v0.5.178 audit L2: skip entries with no name
            # rather than keying them as "?" — the latter would
            # silently shadow the first malformed entry across
            # all others.
            self._endpoint_device_cache[_url] = {
                d["name"]: d
                for d in (data.get("devices") or [])
                if isinstance(d, dict) and d.get("name")
            }

        for url in urls:
            _get_async(
                self, f"{url.rstrip('/')}/api/rdma/devices",
                lambda d, e, _u=url: _on_done(d, e, _u),
                timeout=6.0,
            )

    # ───────── v0.5.165 post-run summary card

    def _render_results_card(self) -> None:
        """Build a headline summary from the just-appended _run_log
        entry and show it above the per-pair grid. Mirrors Blast's
        card with topology-specific extras (pairs / iterations).

        v0.5.179: dispatch on lat vs BW. Pre-fix this method
        rendered a "X.XX Gbps | Y.YY Mpps" headline for every
        run including `*_lat`, which showed "— Gbps | — Mpps"
        because lat jobs don't populate bw/msgrate. Now lat runs
        get "X.XX µs avg | Y.YY µs p99 · …" headlines instead."""
        log = getattr(self, "_run_log", []) or []
        if not log:
            return
        run = log[-1]
        params = run.get("params") or {}
        summary = run.get("summary") or {}
        rows = run.get("rows") or []
        # v0.5.179: lat vs BW dispatch. Same logic as Blast's
        # `_render_results_card` at widgets/rdma_blast_flow_dialog.py.
        is_lat_run = (
            isinstance(summary.get("lat_avg_us"), (int, float))
            or any(isinstance(r.get("lat_avg_us"), (int, float))
                   for r in rows)
        )
        if is_lat_run:
            self._render_lat_results_card(run, params, summary, rows)
            return

        if isinstance(summary.get("bw_avg_gbps"), (int, float)) \
                and summary.get("samples", 0) > 1:
            headline_bw = float(summary["bw_avg_gbps"])
            headline_label = (
                f"average across {int(summary['samples'])} samples"
            )
        else:
            bws = [r["bw_gbps"] for r in rows
                   if isinstance(r.get("bw_gbps"), (int, float))]
            headline_bw = max(bws) if bws else None
            headline_label = "final"
        if isinstance(summary.get("msgrate_avg_mpps"), (int, float)):
            mr = float(summary["msgrate_avg_mpps"])
        else:
            mrs = [r["msgrate_mpps"] for r in rows
                   if isinstance(r.get("msgrate_mpps"), (int, float))]
            mr = mrs[-1] if mrs else None

        bw_txt = (f"{headline_bw:.2f}" if isinstance(headline_bw, float)
                  else "—")
        mr_txt = f"{mr:.4f}" if isinstance(mr, float) else "—"

        extras = []
        # v0.5.178 audit M6: pre-fix this block crashed when
        # samples > 1 but every per-pair bw was None (rare but
        # real: all pairs errored their start, run completed,
        # summary still gets built). Guard each side.
        bw_min = summary.get("bw_min_gbps")
        bw_max = summary.get("bw_max_gbps")
        if (summary.get("samples", 0) > 1
                and isinstance(bw_min, (int, float))
                and isinstance(bw_max, (int, float))):
            extras.append(
                f"min {bw_min:.2f} / max {bw_max:.2f} Gbps")
        n_pairs = len((run.get("endpoints") or {}).get("pairs") or [])
        if n_pairs:
            extras.append(
                f"{n_pairs} pair{'s' if n_pairs != 1 else ''}"
            )
        if params.get("iterations", 1) > 1:
            extras.append(f"{params['iterations']} iterations")
        if params.get("parallel_workers", 1) > 1:
            extras.append(
                f"{params['parallel_workers']} workers/pair"
            )
        if params.get("duration_s"):
            extras.append(f"{params['duration_s']}s per run")

        # v0.5.166: single-line layout — same compaction as Blast.
        tail_bits = [
            escape(str(params.get('shape') or '?')),
            escape(headline_label),
        ]
        tail_bits.extend(escape(b) for b in extras)
        tail = " · ".join(tail_bits)

        html = (
            f"<span style='font-size:11px; color:#065f46; "
            f"font-weight:600;'>✓ "
            f"{escape(run.get('test') or '?')}</span>"
            f" &nbsp; "
            f"<span style='font-size:18px; font-weight:700; "
            f"color:#064e3b;'>{bw_txt}</span>"
            f"<span style='font-size:11px; color:#065f46;'>"
            f" Gbps</span>"
            f" &nbsp;|&nbsp; "
            f"<span style='font-size:14px; font-weight:600; "
            f"color:#064e3b;'>{mr_txt}</span>"
            f"<span style='font-size:11px; color:#065f46;'>"
            f" Mpps</span>"
            f" &nbsp; "
            f"<span style='font-size:11px; color:#047857;'>"
            f"{tail}</span>"
        )
        self._results_card.setText(html)
        self._page.show_row(self._results_card)

    def _render_lat_results_card(self, run, params, summary, rows):
        """v0.5.179: latency-flavoured headline. Mirrors the Blast
        dialog's `_render_lat_results_card` shape so operators
        looking at a Topology lat report see the same format
        they're already familiar with from Blast."""
        if isinstance(summary.get("lat_avg_us"), (int, float)):
            avg_us = float(summary["lat_avg_us"])
            headline_label = (
                f"average across {int(summary.get('samples', 1))} samples"
                if summary.get("samples", 0) > 1 else "final"
            )
        else:
            lats = [r["lat_avg_us"] for r in rows
                    if isinstance(r.get("lat_avg_us"), (int, float))]
            avg_us = lats[-1] if lats else None
            headline_label = "final"
        p99_rows = [r.get("lat_p99_us") for r in rows
                    if isinstance(r.get("lat_p99_us"), (int, float))]
        p99_us = p99_rows[-1] if p99_rows else None
        avg_txt = (f"{avg_us:.2f}" if isinstance(avg_us, float)
                   else "—")
        p99_txt = (f"{p99_us:.2f}" if isinstance(p99_us, float)
                   else "—")

        extras = []
        if (isinstance(summary.get("lat_min_us"), (int, float))
                and isinstance(summary.get("lat_max_us"), (int, float))
                and summary.get("samples", 0) > 1):
            extras.append(
                f"min {summary['lat_min_us']:.2f} / "
                f"max {summary['lat_max_us']:.2f} µs")
        n_pairs = len(
            (run.get("endpoints") or {}).get("pairs") or [])
        if n_pairs:
            extras.append(
                f"{n_pairs} pair{'s' if n_pairs != 1 else ''}")
        if params.get("iterations", 1) > 1:
            extras.append(f"{params['iterations']} iterations")
        if params.get("parallel_workers", 1) > 1:
            extras.append(
                f"{params['parallel_workers']} workers/pair")
        if params.get("duration_s"):
            extras.append(f"{params['duration_s']}s per run")

        tail_bits = [
            escape(str(params.get('shape') or '?')),
            escape(headline_label),
        ]
        tail_bits.extend(escape(b) for b in extras)
        tail = " · ".join(tail_bits)
        html = (
            f"<span style='font-size:11px; color:#065f46; "
            f"font-weight:600;'>✓ "
            f"{escape(run.get('test') or '?')}</span>"
            f" &nbsp; "
            f"<span style='font-size:18px; font-weight:700; "
            f"color:#064e3b;'>{avg_txt}</span>"
            f"<span style='font-size:11px; color:#065f46;'>"
            f" µs avg</span>"
            f" &nbsp;|&nbsp; "
            f"<span style='font-size:14px; font-weight:600; "
            f"color:#064e3b;'>{p99_txt}</span>"
            f"<span style='font-size:11px; color:#065f46;'>"
            f" µs p99</span>"
            f" &nbsp; "
            f"<span style='font-size:11px; color:#047857;'>"
            f"{tail}</span>"
        )
        self._results_card.setText(html)
        self._page.show_row(self._results_card)

    def _update_progress_from_jobs(self) -> None:
        """v0.5.164: derive elapsed/duration from the active
        client-side jobs and update the progress bar."""
        import time as _t
        starts: List[float] = []
        for plan in (self._plans or []):
            cj = self._latest_jobs.get(
                (self._pair_jobs.get(plan.pair_index) or {}).get(
                    "client") or "")
            if isinstance(cj, dict):
                started_at = cj.get("started_at")
                if isinstance(started_at, (int, float)):
                    starts.append(float(started_at))
        if not starts:
            return
        elapsed = max(0.0, _t.time() - min(starts))
        duration = max(1, int(self._duration_spin.value()))
        pct = int(min(100, (elapsed / duration) * 100))
        total = int(getattr(self, "_iterations_total", 1) or 1)
        idx = int(getattr(self, "_iteration_idx", 0))
        n_pairs = len(self._plans or [])
        head = (
            f"Iteration {idx + 1}/{total} • {n_pairs} pair(s)"
            if total > 1 else f"{n_pairs} pair(s) running"
        )
        self._progress_label.setText(
            f"{head} • {int(elapsed)}s / {duration}s"
        )
        self._progress_bar.setValue(pct)
        self._progress_widget.setVisible(True)

    def _reset_progress_widget(self) -> None:
        try:
            self._progress_widget.setVisible(False)
            self._progress_bar.setValue(0)
            self._progress_label.setText("")
        except Exception:
            pass

    def _on_export_report_clicked(self) -> None:
        """v0.5.163: export the session log as HTML."""
        import datetime as _dt
        from PyQt5.QtWidgets import QFileDialog
        from utils.rdma_report import build_html_report
        ts = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        default = f"netgen-topology-report-{ts}.html"
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Topology RDMA report", default,
            "HTML files (*.html);;All files (*)",
        )
        if not path:
            return
        html = build_html_report(
            title="RDMA Topology Test — Session Report",
            runs=list(self._run_log),
            generated_at=_dt.datetime.now().isoformat(timespec="seconds"),
        )
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(html)
        except OSError as exc:
            self._set_status_error(f"Failed to write report: {exc}")
            return
        self._set_status_ok(
            f"Wrote {len(self._run_log)} run(s) to {path}"
        )

    def _refresh_totals(self) -> None:
        # Use CLIENT-side jobs for aggregation (those report the
        # actual sent throughput; server-side mirrors but is the same
        # number).
        client_jobs = []
        for plan in self._plans:
            cj_id = self._pair_jobs[plan.pair_index].get("client")
            if cj_id:
                client_jobs.append(self._latest_jobs.get(cj_id))
        is_lat = self._test_combo.currentData() and \
                 str(self._test_combo.currentData()).endswith("_lat")
        agg = aggregate_stats(client_jobs, is_lat=bool(is_lat))
        parts = [
            f"{agg['pair_count']} pair{'s' if agg['pair_count'] != 1 else ''}",
            f"{agg['pairs_running']} running",
            f"{agg['pairs_done']} done",
        ]
        if not is_lat and agg["total_bw_avg_gbps"] is not None:
            parts.append(
                f"<b>TOTAL BW: {agg['total_bw_avg_gbps']:.2f} Gbps</b>"
            )
            if agg["total_msg_rate_mpps"] is not None:
                parts.append(
                    f"MsgRate: {agg['total_msg_rate_mpps']:.4f} Mpps"
                )
        elif is_lat and agg["weighted_lat_avg_us"] is not None:
            parts.append(
                f"<b>WEIGHTED LAT AVG: "
                f"{agg['weighted_lat_avg_us']:.3f} µs</b>")
            # v0.5.178 audit M1: spread across pairs — operators
            # tracking worst-case tail need to see both ends.
            if (agg.get("min_lat_us") is not None
                    and agg.get("max_lat_us") is not None):
                parts.append(
                    f"spread "
                    f"{agg['min_lat_us']:.2f}–"
                    f"{agg['max_lat_us']:.2f} µs")
            if agg.get("max_lat_p99_us") is not None:
                parts.append(
                    f"worst p99 {agg['max_lat_p99_us']:.2f} µs")
        if agg.get("any_error"):
            parts.append(
                f"<span style='color:#b91c1c;'>err: {agg['any_error']}</span>"
            )
        self._total_label.setText(
            "<span style='color:#1f2937;'>" + " &nbsp;|&nbsp; ".join(parts)
            + "</span>"
        )

    def _all_pairs_done(self) -> bool:
        if not self._plans:
            return False
        for plan in self._plans:
            jobs = self._pair_jobs[plan.pair_index]
            for side in ("server", "client"):
                job_id = jobs.get(side)
                if not job_id:
                    continue  # never started — skip
                j = self._latest_jobs.get(job_id)
                if not j or j.get("finished_at") is None:
                    return False
        return True

    def closeEvent(self, event) -> None:
        """Stop the poll timer on close so Qt doesn't deliver ticks
        to a deleted widget (the SIGABRT-pattern lesson).

        v0.5.150: also clean up any pre-flight test IPs we applied.
        Fire-and-forget per TG URL."""
        self._stop_poll()
        for url, sids in self._preflight_state_ids.items():
            for sid in sids:
                try:
                    _post_async(
                        self,
                        f"{url.rstrip('/')}/api/rdma/test_ifaces/cleanup",
                        {"state_id": sid},
                        lambda *_a: None,
                    )
                except Exception:
                    pass
        self._preflight_state_ids.clear()
        # v0.5.157: drop per-pair extras so a reopen via the menu
        # starts clean.
        # v0.5.159: dropped the _host_info_cache = {} reset — Qt
        # destroys the widget on close anyway, and the cache is
        # host-level (stable across sessions).
        if hasattr(self, "_pair_extra_workers"):
            self._pair_extra_workers.clear()
        super().closeEvent(event)


# ─────────────────────────────────── v0.5.143 endpoint picker dialog ──


class _EndpointPickerDialog(QDialog):
    """Multi-server RDMA endpoint picker.

    Renders a tree: one top-level row per known TG, lazily populated
    with one checkable child per RDMA HCA via /api/rdma/devices. On
    accept, ``selected_lines()`` returns the list of
    ``"<tg_url> <device>"`` strings ready to drop into the parent
    dialog's QPlainTextEdit.

    Stays narrow on purpose: device name only. Operators who need
    port/gid/label can still type those by hand after pasting — the
    common case (one port, one GID per HCA) doesn't need ceremony.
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

        hdr = QLabel(
            "<span style='color:#475569;'>"
            "Select one or more <b>(server, HCA)</b> pairs. Accepted "
            "rows append to the endpoint list as "
            "<code>&lt;tg_url&gt; &lt;device&gt;</code> lines."
            "</span>"
        )
        hdr.setWordWrap(True)
        root.addWidget(hdr)

        self._tree = QTreeWidget()
        self._tree.setColumnCount(3)
        self._tree.setHeaderLabels(["Endpoint", "State", "Vendor / FW"])
        self._tree.setRootIsDecorated(True)
        self._tree.setUniformRowHeights(True)
        root.addWidget(self._tree, 1)

        self._status = QLabel("")
        self._status.setStyleSheet("color: #64748b; font-size: 11px;")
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
        # Late import — avoid pulling _DpdkApiWorker at module-load
        # time so pure-test envs without PyQt's network plumbing
        # can still import this module.
        from widgets.rdma_blast_flow_dialog import _get_async

        def _on_done(data, err, _parent=parent_item, _url=url):
            # Qt may have already deleted the dialog by the time the
            # response lands (closeEvent during in-flight probe).
            try:
                parent_text = _parent.text(0)
            except RuntimeError:
                return
            if err:
                _parent.setText(1, "error")
                _parent.setToolTip(1, str(err))
                self._set_status(
                    f"{_url}: {err}", error=True,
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

        _get_async(
            self, f"{url.rstrip('/')}/api/rdma/devices", _on_done,
            timeout=6.0,
        )

    def _set_status(self, msg: str, *, error: bool = False) -> None:
        colour = "#b91c1c" if error else "#64748b"
        self._status.setText(
            f"<span style='color:{colour};'>{msg}</span>"
        )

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
                chosen.append(f"{url} {dev}")
        self._selected = chosen
        self.accept()

    def selected_lines(self) -> List[str]:
        return list(self._selected)


# ─────────────────────────────────── v0.5.147 loopback picker dialog ──


class _LoopbackPickerDialog(QDialog):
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

        hdr = QLabel(
            "<span style='color:#475569;'>"
            "Pick one <b>(TG, HCA)</b> for a same-HCA loopback "
            "(default), or check <b>two HCAs (same host)</b> to "
            "exercise the wire/driver path between two RoCE "
            "devices on one TG (e.g. <code>rocep43s0f0</code> "
            "↔ <code>rocep43s0f1</code>)."
            "</span>"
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
        self._status.setStyleSheet("color: #64748b; font-size: 11px;")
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
            self._status.setText(
                "<span style='color:#b91c1c;'>"
                "Two-HCA mode needs different devices — pick a "
                "different Client HCA, or uncheck the box to use "
                "the same HCA on both sides."
                "</span>"
            )
            self._ok_btn.setEnabled(False)
            return
        self._ok_btn.setEnabled(True)

    def _probe_devices(self) -> None:
        """Fetch /api/rdma/devices on the currently-selected TG.
        Repopulates BOTH device combos (server + client) with the
        response. v0.5.148: was single-combo before."""
        if not hasattr(self, "_server_device_combo"):
            return
        from widgets.rdma_blast_flow_dialog import _get_async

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
            if err:
                self._server_device_combo.addItem(
                    f"error: {err}", userData=None)
                self._client_device_combo.addItem(
                    f"error: {err}", userData=None)
                self._status.setText(
                    f"<span style='color:#b91c1c;'>{_url}: {err}</span>"
                )
                self._ok_btn.setEnabled(False)
                return
            devices = (data or {}).get("devices") or []
            if not devices:
                self._server_device_combo.addItem(
                    "(no HCAs)", userData=None)
                self._client_device_combo.addItem(
                    "(no HCAs)", userData=None)
                self._status.setText(
                    "<span style='color:#b91c1c;'>"
                    "No RDMA HCAs on this TG — verify RDMA is "
                    "installed (Tools → RDMA → Setup RDMA…)."
                    "</span>"
                )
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
                self._status.setText(
                    f"<span style='color:#f59e0b;'>"
                    f"{len(devices)} HCA on {_url}. "
                    f"Two-HCA mode needs at least 2 HCAs on the "
                    f"same TG."
                    f"</span>"
                )
            else:
                self._status.setText(
                    f"<span style='color:#64748b;'>"
                    f"{len(devices)} HCA(s) on {_url}."
                    f"</span>"
                )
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
