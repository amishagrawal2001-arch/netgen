# widgets/rfc2544_dialog.py
"""
RFC 2544 Throughput Test dialog.

Spirent / Ixia have full-featured RFC 2544 wizards (throughput, latency,
frame loss, back-to-back). This implementation covers the throughput test
(§26.1) — binary-search for the max no-drop rate at each of the 7
standard frame sizes — which is the most commonly run benchmark.

The actual binary search runs server-side via /api/rfc2544/start; the
client kicks it off and polls /api/rfc2544/progress for live results.
"""
from __future__ import annotations

import json
import logging
from typing import Optional

import threading

import requests
from PyQt5.QtCore import Qt, QTimer, QThread, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QKeySequence
from PyQt5.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QFormLayout, QGridLayout, QLabel,
    QLineEdit, QPushButton, QSpinBox, QDoubleSpinBox, QCheckBox,
    QTableWidget, QTableWidgetItem, QGroupBox, QMessageBox, QFileDialog,
    QHeaderView, QMenu, QShortcut, QStyle, QWidget,
)

# v0.3.0: reuse the v0.2.96 Stream-dialog pure-function validators
# for the MAC + IPv4 fields. Live red-border feedback on textChanged
# + a backstop check at _on_start time.
from utils.license import DPDK, why_locked
from utils.server_errors import body_reason, login_problem
from utils.stream_input import validate_mac, validate_ipv4
from utils.stream_ports import split_port

_LIVE_OK_QSS  = ""  # Qt default — respects platform theme
_LIVE_BAD_QSS = "QLineEdit { border: 1px solid #dc2626; background: #fef2f2; }"

logger = logging.getLogger(__name__)

# Standard RFC 2544 frame sizes (bytes). Section 9 of the RFC.
RFC2544_FRAME_SIZES = [64, 128, 256, 512, 1024, 1280, 1518]

# Why a rate is not that of the device under test
_LIMITS = {
    "nothing_arrived": (
        "Nothing arrived, not even at 1,000 packets per second. So this is not the limit of the\n"
        "network: the packets have no way to the port that receives. Check the destination MAC,\n"
        "the VLAN, the frame size that the network allows, and the cable."),
    "receiver_limited": (
        "The receiver was the limit, not the network: packets of the next higher rate "
        "reached its server,\nand it had no time or no room for them. DPDK on the card that "
        "receives counts the most."),
    "tx_rate_limited": (
        "The sender was the limit: it did not reach the rate that was to be tested.\n"
        "DPDK sends the most."),
    "sender_limited": (
        "The sender was the limit: it did not reach a higher rate. Nothing was lost at this one,\n"
        "so the network may do more. DPDK sends the most."),
}


def _ports_of(server: dict) -> list:
    return [str(one["name"]) for one in server.get("interfaces") or ()
            if isinstance(one, dict) and one.get("name") not in (None, "", "lo")]


# v0.5.394 (audit rfc2544 K1): every HTTP call from this dialog used
# to run SYNCHRONOUSLY on the Qt event thread — Start POST (10 s),
# Stop POST (5 s), 2 s-tick poll GET (5 s), export CSV GET (5 s),
# export HTML GET (5 s), and cleanup POST from closeEvent (3 s).
# Worst case: 10 s freeze on a Start against an unreachable server;
# the close button visually sticks for up to 3 s. This worker moves
# the HTTP off the UI thread and hands back the parsed status +
# error + body via a single done(int, str, str) signal, mirroring
# the shape of v0.5.392 H2's _InlineUpdateWorker (stream_logic.py).
class _RfcHttpWorker(QThread):
    done = pyqtSignal(int, str, str)  # (status_code, err_text, body_text)

    def __init__(self, method: str, url: str,
                 json_payload=None, timeout: float = 5.0):
        super().__init__()
        self._method = method.upper()
        self._url = url
        self._json = json_payload
        self._timeout = timeout

    def run(self):
        try:
            if self._method == "GET":
                r = requests.get(self._url, timeout=self._timeout)
            else:
                r = requests.post(
                    self._url,
                    json=self._json,
                    timeout=self._timeout,
                )
            body = ""
            try:
                body = r.text or ""
            except Exception:
                body = ""
            self.done.emit(int(r.status_code), "", body)
        except Exception as exc:
            self.done.emit(0, str(exc), "")


class Rfc2544Dialog(QDialog):
    """Standalone dialog. Lives outside the stream editor since it
    drives the test directly via REST against the server."""

    def __init__(self, parent=None, server_url: Optional[str] = None,
                 tx_iface: str = "", servers=(), receiver_there=None):
        """``servers``: those of the client, for the ports to choose from.
        ``receiver_there(port)``: how another server counts on its port."""
        super().__init__(parent)
        self._servers = [s for s in servers or () if s.get("online", True)]
        self._receiver_there = receiver_there
        self._params: dict = {}     # of the test that was started last
        self._own_test = False      # this window started the one that runs
        self._starting = False      # the server has not answered yet
        self._closed = False
        self._cut_short = False     # by Stop
        self._found = ""            # "ens1 → ens2: " of a test that ran already
        # v0.4.0 compact refresh — tighter geometry now that the form
        # is a 2-column grid instead of a single-column QFormLayout
        # (~150px reclaimed for the results table).
        self.setGeometry(200, 200, 920, 560)
        self.setMinimumSize(920, 460)
        self.server_url = (server_url or "").rstrip("/")
        self.setWindowTitle("RFC 2544 Throughput Test"
                            + (f" — {self.server_url}" if self.server_url else ""))
        self._poll_timer: Optional[QTimer] = None
        self._build_ui()
        # v0.5.392 (audit streams H4): restore persisted test
        # parameters from QSettings. Pre-fix, every open of the
        # RFC 2544 dialog started with hardcoded defaults (TX
        # iface, MACs, IPs, duration, resolution) so operators
        # re-typed the same values every session. Now: restore
        # after the widgets exist; save on Start + Close.
        try:
            self._restore_rfc2544_params()
        except Exception as _r_exc:
            logger.debug(f"[RFC2544] params restore skipped: {_r_exc}")
        if tx_iface:        # the selected port, not the one of the last test
            self.tx_iface_field.setText(tx_iface)

    # ------------------------------------------------------------- UI

    def _build_ui(self):
        # v0.4.0 compact + professional refresh — same widgets/handlers as
        # before, just a 2-column grid instead of a single-column QFormLayout,
        # plus the slate GroupBox stylesheet from RdmaBlastFlowDialog and
        # fixed-width spinboxes. Net effect: ~40% less vertical space in
        # the Test Parameters group, leaving more room for the results table.
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(6)

        self.setStyleSheet(
            "QGroupBox {"
            "  font-weight: 600; color: #334155;"
            "  border: 1px solid #cbd5e1; border-radius: 4px;"
            "  margin-top: 9px; padding: 6px 8px 8px 8px;"
            "}"
            "QGroupBox::title {"
            "  subcontrol-origin: margin; subcontrol-position: top left;"
            "  left: 8px; padding: 0 4px;"
            "}"
        )

        # ── Test Parameters as a 2-column grid.
        params_box = QGroupBox("Test Parameters")
        pg = QGridLayout(params_box)
        pg.setContentsMargins(8, 4, 8, 6)
        pg.setHorizontalSpacing(8)
        pg.setVerticalSpacing(4)

        # Pre-build all the widgets, then place them in 2-col rows.
        self.tx_iface_field = QLineEdit("")
        self.tx_iface_field.setPlaceholderText("a port of this server, e.g. ens1f0np0")
        self.tx_iface_field.setToolTip(
            "Interface that will transmit traffic. Must be DPDK-capable "
            "(libdpdk + tx_worker built) for the line-rate tests."
        )
        self.rx_iface_field = QLineEdit("")
        self.rx_iface_field.setPlaceholderText("the port that receives")
        self.rx_iface_field.setToolTip(
            "The port that receives: another one of this server, or one of another "
            "server, such as TG 1 - ens1f0np0. Not the one that sends: a card does "
            "not get back what it sends.")
        for field, ports in ((self.tx_iface_field, self._ports_here()),
                             (self.rx_iface_field, self._ports_here() + self._ports_elsewhere())):
            self._offer(field, ports)

        # v0.3.11: MAC defaults unified with Blast a DPDK Flow dialog
        # + the Stream templates library (both use 02:00:00:00:00:01/02).
        self.mac_src_field = QLineEdit("02:00:00:00:00:01")
        self.mac_dst_field = QLineEdit("02:00:00:00:00:02")

        self.ip_src_field = QLineEdit("10.0.0.1")
        self.ip_dst_field = QLineEdit("10.0.0.2")

        # v0.3.11: default duration 10 → 60 s per RFC 2544 §26.1.
        self.duration_spin = QSpinBox()
        self.duration_spin.setRange(2, 600)
        self.duration_spin.setValue(60)
        self.duration_spin.setSuffix(" s")
        self.duration_spin.setFixedWidth(110)
        self.duration_spin.setToolTip(
            "Per-step traffic duration. RFC 2544 §26.1 requires 60 s "
            "for a certified trial run; bump to 300 s+ for full "
            "certification reports. Drop to 10–20 s for a fast "
            "sanity check — results below 60 s are NOT RFC 2544 "
            "compliant and should not be reported as such."
        )

        self.loss_spin = QDoubleSpinBox()
        self.loss_spin.setRange(0.0, 50.0)
        self.loss_spin.setSingleStep(0.1)
        self.loss_spin.setValue(0.0)
        self.loss_spin.setSuffix(" %")
        self.loss_spin.setFixedWidth(110)
        self.loss_spin.setToolTip(
            "Maximum acceptable packet-loss percentage for a step to be "
            "'passing'. Default 0.0 = strict no-drop per RFC 2544 §26.1."
        )

        self.resolution_spin = QSpinBox()
        self.resolution_spin.setRange(1000, 10_000_000)
        self.resolution_spin.setSingleStep(10_000)
        self.resolution_spin.setValue(100_000)
        self.resolution_spin.setSuffix(" pps")
        self.resolution_spin.setFixedWidth(140)
        self.resolution_spin.setToolTip(
            "Binary-search resolution. Search stops when the rate band "
            "is narrower than this. Smaller = more accurate, longer test."
        )

        self.dpdk_checkbox = QCheckBox("Use DPDK tx_worker (recommended)")
        self.dpdk_checkbox.setChecked(True)
        self._no_dpdk = why_locked(DPDK)
        if self._no_dpdk:
            self.dpdk_checkbox.setText("Use DPDK (not in your license)")
            self.dpdk_checkbox.setToolTip(f"{self._no_dpdk} Scapy sends the test, which is slower.")
            self.dpdk_checkbox.setChecked(False)
            self.dpdk_checkbox.setEnabled(False)

        self.latency_checkbox = QCheckBox(
            "Capture latency (RFC 2544 §26.2)"
        )
        self.latency_checkbox.setChecked(False)
        self.latency_checkbox.setToolTip(
            "Embed NLAT one-way-latency timestamps in each frame so the "
            "RX side can compute min / p50 / p95 / p99 / max latency. "
            "Requires the latency sampler to be running on the RX side "
            "(auto-started by the server)."
        )

        # Place pairs.
        # Row 0: TX interface | RX interface
        pg.addWidget(QLabel("TX interface:"),  0, 0, Qt.AlignRight)
        pg.addWidget(self.tx_iface_field,      0, 1)
        pg.addWidget(QLabel("RX interface:"),  0, 2, Qt.AlignRight)
        pg.addWidget(self.rx_iface_field,      0, 3)
        # Row 1: Source MAC | Destination MAC
        pg.addWidget(QLabel("Source MAC:"),    1, 0, Qt.AlignRight)
        pg.addWidget(self.mac_src_field,       1, 1)
        pg.addWidget(QLabel("Destination MAC:"), 1, 2, Qt.AlignRight)
        pg.addWidget(self.mac_dst_field,       1, 3)
        # Row 2: Source IPv4 | Destination IPv4
        pg.addWidget(QLabel("Source IPv4:"),   2, 0, Qt.AlignRight)
        pg.addWidget(self.ip_src_field,        2, 1)
        pg.addWidget(QLabel("Destination IPv4:"), 2, 2, Qt.AlignRight)
        pg.addWidget(self.ip_dst_field,        2, 3)
        # Row 3: Duration | Target loss
        pg.addWidget(QLabel("Duration per step:"), 3, 0, Qt.AlignRight)
        pg.addWidget(self.duration_spin,       3, 1)
        pg.addWidget(QLabel("Target loss:"),   3, 2, Qt.AlignRight)
        pg.addWidget(self.loss_spin,           3, 3)
        # Row 4: Binary-search resolution | (free)
        pg.addWidget(QLabel("Binary-search resolution:"), 4, 0, Qt.AlignRight)
        pg.addWidget(self.resolution_spin,     4, 1)
        # Row 5: checkboxes inline across the full width
        cb_row = QHBoxLayout()
        cb_row.setSpacing(16)
        cb_row.addWidget(self.dpdk_checkbox)
        cb_row.addWidget(self.latency_checkbox)
        cb_row.addStretch(1)
        cb_holder = QWidget()
        cb_holder.setLayout(cb_row)
        pg.addWidget(cb_holder, 5, 0, 1, 4)
        # Stretch the input columns evenly.
        pg.setColumnStretch(1, 1)
        pg.setColumnStretch(3, 1)
        root.addWidget(params_box)

        # ── Action row: Start, Stop, Export CSV, Export HTML, status,
        # Close — all on one row to reclaim vertical space.
        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        self.start_btn = QPushButton("Start Test")
        self.start_btn.setStyleSheet(
            "QPushButton { border: 1px solid #2563eb; border-radius: 5px; "
            "padding: 5px 12px; background: #ffffff; color: #1d4ed8; "
            "font-weight: 600; }"
            "QPushButton:hover { background: #eff6ff; }"
            "QPushButton:disabled { color: #9ca3af; border-color: #cbd5e1; }"
        )
        self.start_btn.clicked.connect(self._on_start)
        btn_row.addWidget(self.start_btn)

        self.stop_btn = QPushButton("Stop Test")
        self.stop_btn.setEnabled(False)
        self.stop_btn.setStyleSheet(
            "QPushButton { border: 1px solid #dc2626; border-radius: 5px; "
            "padding: 5px 12px; background: #ffffff; color: #dc2626; "
            "font-weight: 600; }"
            "QPushButton:hover { background: #fef2f2; }"
            "QPushButton:disabled { color: #9ca3af; border-color: #cbd5e1; }"
        )
        self.stop_btn.clicked.connect(self._on_stop)
        btn_row.addWidget(self.stop_btn)

        self.export_btn = QPushButton("Export CSV")
        self.export_btn.setEnabled(False)
        self.export_btn.clicked.connect(self._on_export_csv)
        btn_row.addWidget(self.export_btn)

        self.export_html_btn = QPushButton("Export HTML Report")
        self.export_html_btn.setEnabled(False)
        self.export_html_btn.setToolTip(
            "Save a single-file HTML report (test parameters + full results "
            "table). Open in any browser and Print → Save as PDF for a "
            "formal test deliverable."
        )
        self.export_html_btn.clicked.connect(self._on_export_html)
        btn_row.addWidget(self.export_html_btn)

        btn_row.addSpacing(8)
        self.status_label = QLabel("Idle")
        self.status_label.setStyleSheet("color: #6b7280;")
        btn_row.addWidget(self.status_label, 1)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)
        root.addLayout(btn_row)

        # ── Results table.
        self.results_table = QTableWidget()
        self.results_table.setColumnCount(8)
        self.results_table.setHorizontalHeaderLabels([
            "Frame size\n(bytes)", "Max no-drop\n(pps)", "Throughput\n(Gbps)",
            "% of\nline rate", "Attempts",
            "Latency\np50 (µs)", "Latency\np95 (µs)", "Latency\np99 (µs)",
        ])
        head = self.results_table.horizontalHeader()
        head.setSectionResizeMode(QHeaderView.Stretch)
        head.setMinimumSectionSize(max(
            head.sectionSizeHint(c) for c in range(head.count())))
        # "⚠ 119,047,619" is wider than an eighth of the window, and was
        # shown as "⚠ …" in every row that netgen limited.
        head.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.results_table.verticalHeader().setVisible(False)
        self.results_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.results_table.setRowCount(len(RFC2544_FRAME_SIZES))
        for i, fs in enumerate(RFC2544_FRAME_SIZES):
            item = QTableWidgetItem(str(fs))
            item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self.results_table.setItem(i, 0, item)
            for c in range(1, self.results_table.columnCount()):
                self.results_table.setItem(i, c, QTableWidgetItem("—"))
        root.addWidget(self.results_table, 1)

        # v0.3.0: live red-border feedback on MAC + IPv4 fields. The
        # _on_start path already would have failed on garbage input,
        # but the operator only saw the error AFTER clicking Start +
        # the server rejected. textChanged wiring catches it as they
        # type. Same pattern as v0.2.95 OSPF + v0.2.96 Stream-dialog.
        self._wire_live_validators()

        # v0.3.0: Ctrl+Return = Start Test. Standard modal shortcut
        # missing from this dialog — operators have been clicking
        # Start with the mouse on every run. Scoped to WindowShortcut
        # so it doesn't fire while the dialog isn't active.
        try:
            _start_sc = QShortcut(
                QKeySequence(Qt.CTRL + Qt.Key_Return), self,
            )
            _start_sc.setContext(Qt.WindowShortcut)
            _start_sc.activated.connect(self._on_start_shortcut)
        except Exception:
            pass  # shortcut is convenience; never block dialog open

    # ─────────────────────────────────────── v0.3.0 helpers
    def _own_tg(self) -> str:
        return next((str(s.get("tg_id")) for s in self._servers
                     if str(s.get("address") or "").rstrip("/") == self.server_url), "")

    def _ports_here(self) -> list:
        return [name for s in self._servers if str(s.get("tg_id")) == self._own_tg()
                for name in _ports_of(s)]

    def _ports_elsewhere(self) -> list:
        return [f"TG {s.get('tg_id')} - {name}" for s in self._servers
                if str(s.get("tg_id")) != self._own_tg() for name in _ports_of(s)]

    @staticmethod
    def _offer(field, ports) -> None:
        """A list of these ports at the right end of the field"""
        if not ports:
            return
        menu = QMenu(field)
        for port in ports:
            menu.addAction(port, lambda port=port: field.setText(port))
        choose = field.addAction(field.style().standardIcon(QStyle.SP_ArrowDown),
                                 QLineEdit.TrailingPosition)
        choose.setToolTip("Choose a port")
        choose.triggered.connect(
            lambda: menu.exec_(field.mapToGlobal(field.rect().bottomLeft())))
        field.ports_menu = menu

    def _wire_live_validators(self):
        """Wire textChanged on the MAC + IPv4 QLineEdits so the
        operator sees red-border + tooltip the moment they type
        garbage. Defensive: each field is independent so a missing
        widget doesn't break the others."""
        pairs = [
            ("mac_src_field",  validate_mac),
            ("mac_dst_field",  validate_mac),
            ("ip_src_field",   validate_ipv4),
            ("ip_dst_field",   validate_ipv4),
        ]
        for attr, validator in pairs:
            line = getattr(self, attr, None)
            if line is None:
                continue
            try:
                def _on_change(_t="", _l=line, _v=validator):
                    err = _v(_l.text())
                    _l.setStyleSheet(_LIVE_BAD_QSS if err else _LIVE_OK_QSS)
                    _l.setToolTip(err or "")
                line.textChanged.connect(_on_change)
                _on_change()
            except Exception:
                continue

    def _on_start_shortcut(self):
        """Ctrl+Return handler. Only fires Start if the button is
        enabled — pre-test (no running test) AND no validator-red
        fields. Avoids accidentally re-firing a Start while a test
        is in flight."""
        try:
            if self.start_btn.isEnabled():
                self._on_start()
        except Exception:
            pass

    def _is_test_running(self) -> bool:
        """True when the poll timer is alive and ticking — proxy for
        "the server-side RFC 2544 test is in flight." Used by the
        close-gate path to decide whether to prompt + send /stop."""
        try:
            return (self._poll_timer is not None
                    and self._poll_timer.isActive())
        except Exception:
            return False

    def _stop_test_and_cleanup_timer(self):
        """Tear down everything that needs to die on dialog close:
          * Send /api/rfc2544/stop so the server-side test doesn't
            orphan and keep churning packets on the line. Only for a test
            that this window started: one of somebody else goes on.
          * Stop the poll timer so it doesn't keep firing after the
            dialog widget is destroyed (the GC eventually cleans it
            up, but the explicit stop avoids leaked polling).
        Safe to call when no test is running — both ops no-op."""
        self._closed = True         # a start that is on its way: see its answer
        try:
            if self._poll_timer is not None:
                self._poll_timer.stop()
                self._poll_timer = None
        except Exception:
            pass
        if self.server_url and self._own_test:
            self._own_test = False
            # v0.5.394 (audit rfc2544 K1): fire-and-forget via a
            # daemon threading.Thread rather than requests.post on
            # the UI thread. Two reasons: (a) the sync POST froze
            # the close animation for up to 3 s against an
            # unreachable server, and (b) the dialog widget is being
            # torn down NOW, so a QThread pinned to `self` would
            # race with widget destruction. threading.Thread with
            # daemon=True is fully decoupled from Qt lifecycle — it
            # POSTs, logs, and exits after `self` has already died.
            _url = f"{self.server_url}/api/rfc2544/stop"
            def _fire_and_forget_stop():
                try:
                    requests.post(_url, timeout=3)
                except Exception as _exc:
                    logger.debug(f"[RFC 2544] stop on close failed: {_exc}")
            try:
                threading.Thread(
                    target=_fire_and_forget_stop, daemon=True,
                ).start()
            except Exception as exc:
                logger.debug(f"[RFC 2544] stop on close spawn failed: {exc}")

    # v0.5.392 (audit streams H4): parameter persistence via
    # QSettings. Save on Start + close, restore on __init__.
    # Mirrors v0.5.388 D4 (window layout) + v0.5.389 E2 (device
    # tab columns) shape.
    _RFC2544_SETTINGS_ORG = "netgen"
    _RFC2544_SETTINGS_APP = "netgen-client"
    _RFC2544_KEYS = {
        "tx_iface_field": "rfc2544/tx_iface",
        "rx_iface_field": "rfc2544/rx_iface",
        "mac_src_field": "rfc2544/mac_src",
        "mac_dst_field": "rfc2544/mac_dst",
        "ip_src_field": "rfc2544/ip_src",
        "ip_dst_field": "rfc2544/ip_dst",
        "duration_spin": "rfc2544/duration_s",
        "resolution_spin": "rfc2544/resolution_pps",
    }

    # v0.5.394 (audit rfc2544 K1): mirrors v0.5.392 H2's shape from
    # send_inline_update_to_server (traffic_client/stream_logic.py).
    # Pins live QThread workers on the dialog instance so PyQt5 5.15
    # on Python 3.14 doesn't GC one mid-flight (the SIGABRT race).
    # _release_worker is wired to the worker's finished signal and
    # drops the pin so the list doesn't grow unboundedly across a
    # long session of Start / Stop / Export clicks.
    def _keepalive_worker(self, worker):
        if not hasattr(self, "_live_workers"):
            self._live_workers = []
        self._live_workers.append(worker)

    def _release_worker(self, worker):
        try:
            if hasattr(self, "_live_workers"):
                self._live_workers.remove(worker)
        except ValueError:
            pass
        try:
            worker.deleteLater()
        except Exception:
            pass

    def _rfc2544_settings(self):
        from PyQt5.QtCore import QSettings
        return QSettings(
            self._RFC2544_SETTINGS_ORG, self._RFC2544_SETTINGS_APP)

    def _restore_rfc2544_params(self):
        _s = self._rfc2544_settings()
        # The ports of another server say nothing about this one.
        _same_server = _s.value("rfc2544/server") == self.server_url
        for _attr, _key in self._RFC2544_KEYS.items():
            _val = _s.value(_key)
            if _val is None or ("iface" in _attr and not _same_server):
                continue
            _w = getattr(self, _attr, None)
            if _w is None:
                continue
            try:
                if hasattr(_w, "setValue"):
                    # Numeric spinboxes
                    _w.setValue(int(_val))
                else:
                    _w.setText(str(_val))
            except (ValueError, TypeError, Exception) as _rr_exc:
                logger.debug(
                    f"[RFC2544] restore {_attr} skipped: {_rr_exc}"
                )

    def _save_rfc2544_params(self):
        try:
            _s = self._rfc2544_settings()
            _s.setValue("rfc2544/server", self.server_url)
            for _attr, _key in self._RFC2544_KEYS.items():
                _w = getattr(self, _attr, None)
                if _w is None:
                    continue
                try:
                    if hasattr(_w, "value"):
                        _s.setValue(_key, int(_w.value()))
                    else:
                        _s.setValue(_key, str(_w.text() or "").strip())
                except Exception as _sw_exc:
                    logger.debug(
                        f"[RFC2544] save {_attr} skipped: {_sw_exc}"
                    )
            try:
                _s.sync()
            except Exception:
                pass
        except Exception as _outer:
            logger.debug(f"[RFC2544] save skipped: {_outer}")

    def closeEvent(self, event):
        """v0.3.0: gate window-close (X button + Esc + accept) behind
        a confirmation when a test is running. Without this the
        operator could orphan a long benchmark run server-side AND
        leak the QTimer client-side. Both bad — RFC 2544 tests can
        run for 7 frame sizes × duration_per_step seconds and the
        operator usually wants the result they're waiting for."""
        if self._own_test and self._is_test_running():
            confirm = QMessageBox.question(
                self,
                "Test in progress",
                "An RFC 2544 test is currently running.\n\n"
                "Closing this dialog will cancel the test on the "
                "server (no partial results saved).\n\n"
                "Continue and cancel the test?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if confirm != QMessageBox.Yes:
                event.ignore()
                return
        self._stop_test_and_cleanup_timer()
        # v0.5.392 (audit streams H4): persist current params on
        # close so the next open starts with the operator's last
        # values instead of hardcoded defaults.
        try:
            self._save_rfc2544_params()
        except Exception as _cs_exc:
            logger.debug(f"[RFC2544] close-save skipped: {_cs_exc}")
        super().closeEvent(event)

    def reject(self):
        """Esc key path — route through the same gate as closeEvent
        so the test-in-progress confirmation fires on Esc too."""
        if self._own_test and self._is_test_running():
            confirm = QMessageBox.question(
                self,
                "Test in progress",
                "Cancel the running RFC 2544 test and close?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if confirm != QMessageBox.Yes:
                return
        self._stop_test_and_cleanup_timer()
        super().reject()

    def accept(self):
        """Close button path — same gate as Esc. Pre-v0.3.0 the
        Close button connected straight to QDialog.accept and
        silently orphaned any running test."""
        if self._own_test and self._is_test_running():
            confirm = QMessageBox.question(
                self,
                "Test in progress",
                "Cancel the running RFC 2544 test and close?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if confirm != QMessageBox.Yes:
                return
        self._stop_test_and_cleanup_timer()
        super().accept()

    # ------------------------------------------------------------- Logic

    def _on_start(self):
        if not self.server_url:
            QMessageBox.warning(self, "No server",
                                "No server URL — can't run the test.")
            return

        # v0.5.392 (audit streams H4): persist parameters on
        # Start too so a crash mid-test doesn't lose the
        # operator's setup.
        try:
            self._save_rfc2544_params()
        except Exception as _ss_exc:
            logger.debug(f"[RFC2544] start-save skipped: {_ss_exc}")

        # v0.3.0: pre-submit MAC + IPv4 validation. The live red-border
        # validators already flag bad input as the operator types, but
        # the operator can still click Start with the warning ignored.
        # Backstop here so the server never sees garbage.
        errors = []
        if not self.tx_iface_field.text().strip():
            errors.append("  • TX interface: enter the port that sends")
        tx = split_port(self.tx_iface_field.text())
        rx = split_port(self.rx_iface_field.text())
        far = bool(rx[0]) and rx[0] != self._own_tg()
        if tx[0] not in ("", self._own_tg()):
            errors.append("  • TX interface: it has to be a port of "
                          f"{self.server_url}. To send from another server, select "
                          "that one before you open this window")
        if not rx[1]:
            errors.append("  • RX interface: enter the port that receives")
        elif not far and rx[1] == tx[1]:
            errors.append("  • RX interface: choose another port than the one that "
                          "sends. A card does not get back what it sends")
        if far and self.latency_checkbox.isChecked():
            errors.append("  • Capture latency: untick it, or choose two ports of one "
                          "server. Two servers have two clocks")
        for label, value, validator in [
            ("Source MAC",       self.mac_src_field.text(), validate_mac),
            ("Destination MAC",  self.mac_dst_field.text(), validate_mac),
            ("Source IPv4",      self.ip_src_field.text(),  validate_ipv4),
            ("Destination IPv4", self.ip_dst_field.text(),  validate_ipv4),
        ]:
            err = validator(value)
            if err is not None:
                errors.append(f"  • {label}: {err}")
        if errors:
            QMessageBox.warning(
                self,
                "Test parameters invalid",
                "Fix these fields and click "
                "Start Test again:\n\n" + "\n".join(errors),
            )
            return

        # v0.4.0 pre-flight: warn the operator when Scapy is selected
        # for a test that includes frame sizes small enough to require
        # rates Scapy cannot generate. Operator scenario from the field:
        # 400G Mellanox NIC + Scapy + 64B start → 595 Mpps line rate,
        # ~0.5 Mpps Scapy ceiling → 100% loss on every probe → table
        # of dashes after 60+ minutes of test time. By the time the
        # operator looks at the results, they've wasted an hour on
        # what was structurally a doomed test.
        #
        # The check is intentionally conservative: trigger only when
        # the smallest frame size is ≤256B (high-pps regime) AND DPDK
        # is unchecked. 1518B/1024B Scapy tests on 1G/10G links are
        # still a valid use case so we don't warn there.
        if not self.dpdk_checkbox.isChecked():
            small_sizes = [s for s in RFC2544_FRAME_SIZES if s <= 256]
            if small_sizes:
                pps_envelope_kpps = 500  # generous upper bound for Scapy
                # Rough rate the test will try at the smallest size on
                # a 10G link — used only to make the message concrete.
                example_pps_10g_64b = 14_880_000
                msg = (
                    "<b>Scapy is selected but the test includes frame "
                    f"sizes ≤{max(small_sizes)} B.</b><br><br>"
                    "Scapy's realistic TX ceiling is around <b>"
                    f"{pps_envelope_kpps} kpps</b> per stream. "
                    "RFC 2544 at 64 B probes at line rate — that's "
                    f"~{example_pps_10g_64b // 1_000_000} Mpps on a "
                    "10 G link, ~148 Mpps on 100 G, ~595 Mpps on 400 G "
                    "(~1000× over Scapy's envelope).<br><br>"
                    "Without DPDK the binary search will see 100% "
                    "loss at every probe (TX can't reach the rate it's "
                    "trying to test). Result: every frame size reports "
                    "<code>max_no_drop_pps = 0</code> — a wall of "
                    "dashes after 60+ minutes of test time.<br><br>"
                    "<b>Three sensible paths:</b><br>"
                    + ("1. <b>Add DPDK to your license</b>, see Help → License Status….<br>"
                       if self._no_dpdk else
                       "1. <b>Enable DPDK</b> (the checkbox you unchecked) — "
                       "requires DPDK installed on the target.<br>") +
                    "2. <b>Run only on a slow link</b> where Scapy can "
                    "actually reach line rate (1 G + 1518 B = ~82 kpps; "
                    "Scapy handles that).<br>"
                    "3. <b>Continue anyway</b> — useful only if you're "
                    "intentionally testing the TX path's small-frame "
                    "ceiling, not measuring NIC/link performance."
                )
                resp = QMessageBox.warning(
                    self, "Scapy + small frames — likely doomed test",
                    msg,
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No,
                )
                if resp != QMessageBox.Yes:
                    return

        params = {
            "tx_iface": tx[1],
            "rx_iface": self.rx_iface_field.text().strip() if far else rx[1],
            "frame_sizes": RFC2544_FRAME_SIZES,
            "duration_per_step": self.duration_spin.value(),
            "target_loss_pct": self.loss_spin.value(),
            "resolution_pps": self.resolution_spin.value(),
            "mac_src": self.mac_src_field.text().strip(),
            "mac_dst": self.mac_dst_field.text().strip(),
            "ip_src": self.ip_src_field.text().strip(),
            "ip_dst": self.ip_dst_field.text().strip(),
            "dpdk_enable": self.dpdk_checkbox.isChecked() and not self._no_dpdk,
            "capture_latency": self.latency_checkbox.isChecked(),
        }
        if far:
            there = self._receiver_there(self.rx_iface_field.text().strip()) if \
                self._receiver_there else {"not_counted": "It is not known here"}
            if there.get("not_counted"):
                QMessageBox.warning(
                    self, "The RX port can't count",
                    f"{self.rx_iface_field.text().strip()} can't be the port that "
                    f"receives: {there['not_counted']}.")
                return
            params["rx_elsewhere"] = there
        self._send_start(params)

    def look_for_a_test(self) -> None:
        """Show the test that runs on the server already, if there is one: of
        a window that was closed, or of another client. It could not be seen
        or stopped, and Start was refused."""
        _w = _RfcHttpWorker("GET", f"{self.server_url}/api/rfc2544/progress", timeout=5.0)
        _w.done.connect(self._on_look)
        _w.finished.connect(lambda w=_w: self._release_worker(w))
        self._keepalive_worker(_w)
        _w.start()

    def _on_look(self, status_code: int, err: str, body: str) -> None:
        try:
            data = json.loads(body) if body and status_code == 200 else {}
        except ValueError:
            data = {}
        if (not isinstance(data, dict) or not data.get("running") or self._closed
                or self._starting or self._is_test_running()):
            return
        params = data.get("params") or {}
        for name, field in (("tx_iface", self.tx_iface_field), ("rx_iface", self.rx_iface_field),
                            ("mac_src", self.mac_src_field), ("mac_dst", self.mac_dst_field),
                            ("ip_src", self.ip_src_field), ("ip_dst", self.ip_dst_field)):
            field.setText(str(params.get(name) or field.text()))
        for name, spin, kind in (("duration_per_step", self.duration_spin, int),
                                 ("target_loss_pct", self.loss_spin, float),
                                 ("resolution_pps", self.resolution_spin, int)):
            try:
                spin.setValue(kind(params.get(name, spin.value())))
            except (TypeError, ValueError):
                pass
        self.dpdk_checkbox.setChecked(bool(params.get("dpdk_enable", True)))
        self.latency_checkbox.setChecked(bool(params.get("capture_latency")))
        self._params = params
        self._found = "Started before: "
        self.start_btn.setEnabled(False)
        self._follow_test()

    def _send_start(self, params: dict) -> None:
        self._params = params
        self._starting, self._found = True, ""
        url = f"{self.server_url}/api/rfc2544/start"
        # v0.5.394 (audit rfc2544 K1): fire the Start POST on a worker
        # thread. Pre-fix, the sync `requests.post(url, timeout=10)`
        # froze the whole UI for up to 10 s when the server was
        # unreachable — cursor pinwheel, buttons dead, no way to
        # cancel. Now: disable Start optimistically so the operator
        # can't double-click while we're negotiating, then hand off
        # to _RfcHttpWorker and handle the result in
        # _on_start_response.
        self.start_btn.setEnabled(False)
        self.status_label.setText("Starting…")
        self.status_label.setStyleSheet("color: #1d4ed8; font-weight: 600;")
        _w = _RfcHttpWorker(
            "POST", url, json_payload=params, timeout=15.0,
        )
        _w.done.connect(self._on_start_response)
        _w.finished.connect(lambda w=_w: self._release_worker(w))
        self._keepalive_worker(_w)
        _w.start()

    def _on_start_response(self, status_code: int, err: str, body: str):
        """Runs on the UI thread when the _on_start POST resolves."""
        self._starting = False
        if self._closed:
            # Nobody sees that test any more, or is there for a question
            if not err and 200 <= status_code < 300:
                self._own_test = True
                self._stop_test_and_cleanup_timer()
            return
        if err:
            QMessageBox.warning(self, "Start failed", err)
            self.start_btn.setEnabled(True)
            self.status_label.setText("")
            return
        try:
            data = json.loads(body) if body else {}
        except Exception as _exc:
            QMessageBox.warning(
                self, "Start failed",
                f"Malformed server response (HTTP {status_code}): {_exc}",
            )
            self.start_btn.setEnabled(True)
            self.status_label.setText("")
            return
        if data.get("warning") == "destination_unreachable":
            self.start_btn.setEnabled(True)
            self.status_label.setText("")
            if QMessageBox.question(
                    self, "The destination does not answer",
                    f"{self._params.get('ip_dst')} does not answer a ping from "
                    f"{self._params.get('tx_iface')}. That is normal when the address "
                    f"belongs to no device. The packets need the right destination MAC "
                    f"then.\n\nStart the test?",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes) == QMessageBox.Yes:
                self._send_start({**self._params, "confirm_unreachable": True})
            return
        if not data.get("ok"):
            QMessageBox.warning(self, "Start refused",
                                data.get("error") or f"The server answered HTTP {status_code}.")
            self.start_btn.setEnabled(True)
            self.status_label.setText("")
            if status_code == 409:
                self.look_for_a_test()
            return
        self._own_test = True
        if self._params.get("rx_elsewhere") and not data.get("rx_elsewhere"):
            self._on_stop()
            self.start_btn.setEnabled(True)
            QMessageBox.warning(
                self, "Upgrade the server",
                f"{self.server_url} runs an older netgen that can't test to a port of "
                f"another server. The test was stopped.")
            return

        self._follow_test()

    def _follow_test(self) -> None:
        self._cut_short = False
        self.stop_btn.setEnabled(True)
        self.export_btn.setEnabled(False)
        self.status_label.setText("Test running…")
        self.status_label.setStyleSheet("color: #1d4ed8; font-weight: 600;")
        # Reset results across ALL data columns (8 in 0.2.59).
        for i in range(len(RFC2544_FRAME_SIZES)):
            for c in range(1, self.results_table.columnCount()):
                self.results_table.item(i, c).setText("—")
                self.results_table.item(i, c).setToolTip("")
        # Poll every 2s
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(2000)
        self._poll_timer.timeout.connect(self._poll_progress)
        self._poll_timer.start()
        # Kick once immediately so status updates fast
        self._poll_progress()

    def _poll_progress(self):
        # v0.5.394 (audit rfc2544 K1): the QTimer tick fires on the
        # Qt event loop; the previous `requests.get(..., timeout=5)`
        # here blocked the entire UI for up to 5 s per poll cycle if
        # the server was slow. Now spawn a worker and let it hand the
        # response back via _on_poll_response. If the previous worker
        # from a slow tick is still running, skip this tick — better
        # to miss one 2 s sample than to stack workers on a wedged
        # server.
        if getattr(self, "_poll_in_flight", False):
            logger.debug(
                "[RFC 2544] previous poll still in flight; skipping tick"
            )
            return
        self._poll_in_flight = True
        _w = _RfcHttpWorker(
            "GET",
            f"{self.server_url}/api/rfc2544/progress",
            timeout=5.0,
        )
        _w.done.connect(self._on_poll_response)
        _w.finished.connect(lambda w=_w: self._release_worker(w))
        self._keepalive_worker(_w)
        _w.start()

    def _on_poll_response(self, status_code: int, err: str, body: str):
        """Runs on the UI thread when a /api/rfc2544/progress GET resolves."""
        self._poll_in_flight = False
        if self._closed:
            return
        # v0.5.373 (audit rfc2544-poll-swallows-exceptions): pre-fix
        # a broad `except Exception: return` silently swallowed every
        # poll failure. If the server crashed mid-test the 2s timer
        # kept firing forever, `data.get("running")` never resolved,
        # Start/Stop stayed disabled, and the operator was stuck at
        # "Test running..." with no signal that anything was wrong.
        # Now: track consecutive failures; after N=5 (10s), stop the
        # timer, re-enable controls, surface a status label + toast
        # so the operator knows the poll wedged and can retry.
        if not hasattr(self, "_poll_consecutive_fail"):
            self._poll_consecutive_fail = 0
        _parse_ok = False
        data = {}
        if not err:
            try:
                data = json.loads(body) if body else {}
                _parse_ok = True
            except Exception as _exc:
                err = f"malformed body: {_exc}"
        if _parse_ok:
            self._poll_consecutive_fail = 0
        else:
            self._poll_consecutive_fail += 1
            logger.debug(
                f"[RFC 2544] poll failed "
                f"({self._poll_consecutive_fail}/5): {err}"
            )
            if self._poll_consecutive_fail >= 5:
                logger.warning(
                    "[RFC 2544] poll wedged after 5 consecutive "
                    "failures — stopping timer + re-enabling controls"
                )
                try:
                    if hasattr(self, "_poll_timer") and self._poll_timer:
                        self._poll_timer.stop()
                except Exception:
                    pass
                self.start_btn.setEnabled(True)
                self.stop_btn.setEnabled(False)
                self.export_btn.setEnabled(False)
                self.status_label.setText(
                    "Poll lost — server unreachable. Click Start to retry."
                )
                self.status_label.setStyleSheet(
                    "color: #b91c1c; font-weight: 600;"
                )
                try:
                    from PyQt5.QtWidgets import QMessageBox as _QMB
                    _QMB.warning(
                        self, "RFC 2544 poll lost",
                        "Lost contact with the RFC 2544 server after "
                        "5 consecutive failed polls (10 s).\n\n"
                        "The test may have crashed, or the server may "
                        "have restarted. Check server logs and click "
                        "Start to retry.",
                    )
                except Exception:
                    pass
            return

        # Update results table
        results, limited = data.get("progress") or [], 0
        for entry in results:
            fs = entry.get("frame_size")
            try:
                row = RFC2544_FRAME_SIZES.index(fs)
            except ValueError:
                continue
            pps = entry.get("max_no_drop_pps", 0)
            gbps = entry.get("max_no_drop_gbps", 0)
            pct = entry.get("pct_of_line_rate", 0)
            attempts = len(entry.get("attempts") or [])
            self.results_table.item(row, 1).setText(f"{int(pps):,}")
            self.results_table.item(row, 2).setText(f"{gbps:.2f}")
            self.results_table.item(row, 3).setText(f"{pct:.1f}%")
            self.results_table.item(row, 4).setText(str(attempts))
            limit = _LIMITS.get(entry.get("diagnosis"), "")
            limited += bool(limit)
            if limit:
                self.results_table.item(row, 1).setText(f"⚠ {int(pps):,}")
            for col in range(1, 5):
                self.results_table.item(row, col).setToolTip(limit)
            again = sum(bool(one.get("repeated")) for one in entry.get("attempts") or [])
            if again:
                self.results_table.item(row, 4).setToolTip(
                    f"{again} of them {'was' if again == 1 else 'were'} done again: the receiving server "
                    "itself lost a few packets,\nwhich says nothing about the network.")
            # Latency columns — 0.2.59 added them; pre-0.2.59 servers
            # don't supply the dict, so an "—" fallback keeps the table
            # usable against any server version.
            lat = entry.get("latency") or {}
            for col, key in ((5, "p50_us"), (6, "p95_us"), (7, "p99_us")):
                v = lat.get(key)
                self.results_table.item(row, col).setText(
                    f"{v:.1f}" if isinstance(v, (int, float)) else "—"
                )

        # Status line + v0.4.0 in-flight row preview. The current_step
        # dict carries the frame_size + trying_pps + iteration_count +
        # last_attempt of the binary search that's actively running.
        # Before v0.4.0 the operator stared at a row of dashes for
        # 13+ minutes per frame size while the search converged; now
        # we surface "iter N, trying X pps, loss Y%" mid-search so
        # there's visible progress between completed frame sizes.
        completed_sizes = {e.get("frame_size") for e in results}
        cs = data.get("current_step")
        if cs:
            fs = cs.get("frame_size")
            self.status_label.setText(
                f"{self._found}Testing {fs}B — {cs.get('phase', '')}"
            )
            if fs is not None and fs not in completed_sizes:
                try:
                    row = RFC2544_FRAME_SIZES.index(fs)
                except ValueError:
                    row = None
                if row is not None:
                    last = cs.get("last_attempt") or {}
                    iters = cs.get("iteration_count")
                    trying = last.get("pps") or cs.get("trying_pps")
                    loss = last.get("loss_pct")
                    # Max no-drop pps: italicized "trying" hint
                    if isinstance(trying, (int, float)):
                        self.results_table.item(row, 1).setText(
                            f"trying {int(trying):,}"
                        )
                    # Throughput + % of line rate stay blank during run
                    self.results_table.item(row, 2).setText("—")
                    self.results_table.item(row, 3).setText(
                        f"loss {loss:.1f}%"
                        if isinstance(loss, (int, float)) else "—"
                    )
                    # Attempts: iteration counter live
                    if isinstance(iters, int):
                        self.results_table.item(row, 4).setText(
                            f"iter {iters}"
                        )
                    # Lat columns stay "—" — only sampled at convergence

        # Reset in-flight rows when the search has moved on to a
        # frame size further down the list. Without this the previous
        # frame size's "trying X" line would linger until the next
        # poll happens to land on a completed entry.
        for row, fs in enumerate(RFC2544_FRAME_SIZES):
            if fs in completed_sizes:
                continue
            if cs and cs.get("frame_size") == fs:
                continue
            # Frame size not yet started AND not currently running →
            # reset any leftover "trying X" hint.
            if self.results_table.item(row, 1) is not None:
                txt = self.results_table.item(row, 1).text()
                if txt.startswith("trying") or txt.startswith("iter"):
                    self.results_table.item(row, 1).setText("—")
                    self.results_table.item(row, 3).setText("—")
                    self.results_table.item(row, 4).setText("—")

        # Done?
        if not data.get("running"):
            self._own_test, self._found = False, ""
            if self._poll_timer:
                self._poll_timer.stop()
                self._poll_timer = None
            self.start_btn.setEnabled(True)
            self.stop_btn.setEnabled(False)
            err = data.get("error")
            if err:
                self.status_label.setText(f"Failed: {err}")
                self.status_label.setStyleSheet("color: #dc2626; font-weight: 600;")
            else:
                self.status_label.setText(
                    f"{'Stopped' if self._cut_short else 'Done'} — "
                    f"{len(results)}/{len(RFC2544_FRAME_SIZES)} frame sizes"
                    + (f". ⚠ {limited} limited by netgen: see their tooltip" if limited else "")
                )
                self.status_label.setStyleSheet("color: #15803d; font-weight: 600;")
                self.export_btn.setEnabled(bool(results))
                self.export_html_btn.setEnabled(bool(results))

    def _on_stop(self):
        """Cooperative cancel — POST /api/rfc2544/stop and let the next
        poll tick discover that running=False. Disable the button so
        the user can't double-click while the server is processing."""
        self.stop_btn.setEnabled(False)
        self._cut_short = True
        self.status_label.setText("Stopping…")
        self.status_label.setStyleSheet("color: #b91c1c; font-weight: 600;")
        # v0.5.394 (audit rfc2544 K1): the sync POST here (5 s timeout)
        # froze the UI for up to 5 s if the server was slow. Move to
        # worker; the reply is only used for a debug log line.
        _w = _RfcHttpWorker(
            "POST",
            f"{self.server_url}/api/rfc2544/stop",
            timeout=5.0,
        )
        _w.done.connect(self._on_stop_response)
        _w.finished.connect(lambda w=_w: self._release_worker(w))
        self._keepalive_worker(_w)
        _w.start()

    def _on_stop_response(self, status_code: int, err: str, body: str):
        """Logs the outcome of an /api/rfc2544/stop POST. Kept minimal:
        the operator sees real state from the next poll tick, not from
        this reply. A test that could not be stopped goes on: say why, and
        let the user try again."""
        if err:
            logger.warning(f"[RFC 2544] stop request failed: {err}")
        elif status_code < 200 or status_code >= 300:
            logger.warning(
                f"[RFC 2544] stop returned {status_code}: {body[:200]}"
            )
        else:
            return
        if self._closed or not self._is_test_running():
            return
        self._cut_short = False
        self.stop_btn.setEnabled(True)
        try:
            answer = json.loads(body) if body else {}
        except ValueError:
            answer = {}
        QMessageBox.warning(self, "Not Stopped", "The test still runs. " + (
            "The server did not answer." if err else
            login_problem(status_code, answer.get("error") if isinstance(answer, dict) else "")
            if status_code in (401, 403) else body_reason(answer, status_code)))

    def _on_export_csv(self):
        # Timestamped default filename — operator hits Save without
        # typing, and re-exports don't silently overwrite the previous
        # one. Same YYYY-MM-DD_HH-MM-SS convention as the HTML export
        # below + preflight findings export (v0.2.74).
        import datetime as _dt
        default_name = (f"rfc2544_results_"
                        f"{_dt.datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.csv")
        path, _ = QFileDialog.getSaveFileName(
            self, "Export RFC 2544 Results", default_name,
            "CSV (*.csv)"
        )
        if not path:
            return
        # v0.5.394 (audit rfc2544 K1): the sync GET (5 s timeout) froze
        # the UI between operator clicking Save and the file being
        # written. Now: spawn worker, capture chosen path in closure,
        # write file in the response slot.
        _w = _RfcHttpWorker(
            "GET",
            f"{self.server_url}/api/rfc2544/progress",
            timeout=5.0,
        )
        _w.done.connect(
            lambda status, err, body, _p=path:
            self._on_export_csv_response(status, err, body, _p)
        )
        _w.finished.connect(lambda w=_w: self._release_worker(w))
        self._keepalive_worker(_w)
        _w.start()

    def _on_export_csv_response(self, status_code: int, err: str,
                                body: str, path: str):
        if err:
            QMessageBox.warning(self, "Export failed", err)
            return
        try:
            data = json.loads(body) if body else {}
        except Exception as _exc:
            QMessageBox.warning(
                self, "Export failed",
                f"Malformed server response (HTTP {status_code}): {_exc}",
            )
            return
        rows = data.get("progress") or []
        try:
            with open(path, "w") as f:
                # 0.2.59: added p50/p95/p99 latency columns. Empty when
                # capture-latency was off or the server doesn't supply
                # them (pre-0.2.59).
                f.write("frame_size_bytes,max_no_drop_pps,throughput_gbps,"
                        "pct_of_line_rate,line_rate_pps,attempts,"
                        "lat_p50_us,lat_p95_us,lat_p99_us\n")
                for entry in rows:
                    lat = entry.get("latency") or {}
                    def _fmt(v):
                        return f"{v:.2f}" if isinstance(v, (int, float)) else ""
                    f.write(
                        f"{entry.get('frame_size')},"
                        f"{entry.get('max_no_drop_pps')},"
                        f"{entry.get('max_no_drop_gbps')},"
                        f"{entry.get('pct_of_line_rate')},"
                        f"{entry.get('line_rate_pps')},"
                        f"{len(entry.get('attempts') or [])},"
                        f"{_fmt(lat.get('p50_us'))},"
                        f"{_fmt(lat.get('p95_us'))},"
                        f"{_fmt(lat.get('p99_us'))}\n"
                    )
            QMessageBox.information(self, "Export complete",
                                    f"Wrote {len(rows)} row(s) to {path}")
        except Exception as e:
            QMessageBox.warning(self, "Export failed", f"{e}")


    # ──────────────────────────────────────────────────── HTML report
    def _on_export_html(self):
        """Save a single-file, self-contained HTML test report. Pulls the
        latest /api/rfc2544/progress + the dialog's params, formats them
        into a printable layout, writes the file. Browser's Print → Save
        as PDF handles the PDF need without adding a PDF dep."""
        from PyQt5.QtWidgets import QFileDialog, QMessageBox
        import datetime as _dt

        # YYYY-MM-DD_HH-MM-SS — matches the CSV export above and the
        # preflight findings export (v0.2.74) so all of netgen's
        # exports sort naturally next to each other on disk.
        path, _ = QFileDialog.getSaveFileName(
            self, "Export RFC 2544 Report",
            f"rfc2544_report_{_dt.datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.html",
            "HTML (*.html)"
        )
        if not path:
            return
        # v0.5.394 (audit rfc2544 K1): same shape as _on_export_csv —
        # worker fires the GET, response slot builds + writes the HTML.
        _w = _RfcHttpWorker(
            "GET",
            f"{self.server_url}/api/rfc2544/progress",
            timeout=5.0,
        )
        _w.done.connect(
            lambda status, err, body, _p=path:
            self._on_export_html_response(status, err, body, _p)
        )
        _w.finished.connect(lambda w=_w: self._release_worker(w))
        self._keepalive_worker(_w)
        _w.start()

    def _on_export_html_response(self, status_code: int, err: str,
                                 body: str, path: str):
        if err:
            QMessageBox.warning(
                self, "Export failed",
                f"Could not fetch progress: {err}",
            )
            return
        try:
            data = json.loads(body) if body else {}
        except Exception as _exc:
            QMessageBox.warning(
                self, "Export failed",
                f"Malformed server response (HTTP {status_code}): {_exc}",
            )
            return
        rows = data.get("progress") or []
        params = self._current_params_for_report()
        html = build_rfc2544_html_report(params, rows,
                                         server_url=self.server_url)
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(html)
            QMessageBox.information(
                self, "Export complete",
                f"Wrote HTML report to:\n{path}\n\n"
                f"Open in a browser; Print → Save as PDF for a PDF version."
            )
        except Exception as e:
            QMessageBox.warning(self, "Export failed", f"{e}")

    def _current_params_for_report(self) -> dict:
        """Snapshot of the dialog's current parameter widgets. Used by
        the HTML report; kept separate from `_on_start`'s payload so the
        report can include user-friendly labels (e.g. "10 s") rather
        than raw ints."""
        return {
            "tx_iface": self.tx_iface_field.text().strip(),
            "rx_iface": self.rx_iface_field.text().strip(),
            "mac_src": self.mac_src_field.text().strip(),
            "mac_dst": self.mac_dst_field.text().strip(),
            "ip_src":  self.ip_src_field.text().strip(),
            "ip_dst":  self.ip_dst_field.text().strip(),
            "duration_per_step": self.duration_spin.value(),
            "target_loss_pct":   self.loss_spin.value(),
            "resolution_pps":    self.resolution_spin.value(),
            "dpdk_enable":       self.dpdk_checkbox.isChecked(),
            "capture_latency":   self.latency_checkbox.isChecked(),
        }


def build_rfc2544_html_report(params: dict, rows: list,
                              server_url: str = "") -> str:
    """Render a single self-contained HTML report. Pure-function — easy
    to unit-test without spinning up the dialog.

    Layout:
      1. Header (test name + timestamp).
      2. Parameter block (two-column key/value).
      3. Results table (one row per frame size, all 8 columns).
      4. Summary footer (best throughput, server URL).

    No external CSS / JS / images so the file is a fully portable
    deliverable. Print-friendly: a single @media print rule shrinks the
    margins for clean PDF export.
    """
    import datetime as _dt
    import html as _h

    def esc(v):
        return _h.escape(str(v if v is not None else ""))

    def fmt_lat(lat, key):
        v = (lat or {}).get(key)
        return f"{v:.1f}" if isinstance(v, (int, float)) else "—"

    pieces = []
    pieces.append("<!doctype html><html><head><meta charset='utf-8'>")
    pieces.append("<title>RFC 2544 Throughput Test Report</title>")
    pieces.append("""
    <style>
      body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI',
             sans-serif; color: #111827; margin: 36px; max-width: 1100px; }
      h1   { margin: 0 0 4px 0; font-size: 22px; color: #0f172a; }
      .sub { color: #64748b; font-size: 13px; margin-bottom: 24px; }
      h2   { font-size: 14px; color: #475569; margin: 24px 0 8px 0;
             text-transform: uppercase; letter-spacing: 0.5px; }
      table.kv { border-collapse: collapse; }
      table.kv td { padding: 4px 14px 4px 0; font-size: 13px; vertical-align: top; }
      table.kv td.k { color: #64748b; }
      table.kv td.v { color: #0f172a; font-family: 'SF Mono', Menlo, monospace; }
      table.results { border-collapse: collapse; width: 100%; margin-top: 8px; }
      table.results th, table.results td {
          border: 1px solid #e2e8f0; padding: 6px 10px;
          font-size: 12px; text-align: right;
      }
      table.results th { background: #f1f5f9; color: #475569; font-weight: 600; }
      table.results td:first-child, table.results th:first-child { text-align: center; }
      .foot { color: #94a3b8; font-size: 11px; margin-top: 28px;
              border-top: 1px solid #e2e8f0; padding-top: 12px; }
      @media print { body { margin: 16px; } }
    </style></head><body>""")

    now = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    pieces.append(f"<h1>RFC 2544 Throughput Test Report</h1>")
    pieces.append(f"<div class='sub'>Generated {esc(now)}"
                  + (f" · {esc(server_url)}" if server_url else "")
                  + "</div>")

    # Parameters
    pieces.append("<h2>Test parameters</h2><table class='kv'>")
    label_map = [
        ("TX interface",         "tx_iface"),
        ("RX interface",         "rx_iface"),
        ("Source MAC",           "mac_src"),
        ("Destination MAC",      "mac_dst"),
        ("Source IPv4",          "ip_src"),
        ("Destination IPv4",     "ip_dst"),
        ("Duration per step (s)", "duration_per_step"),
        ("Target loss (%)",      "target_loss_pct"),
        ("Resolution (pps)",     "resolution_pps"),
        ("DPDK tx_worker",       "dpdk_enable"),
        ("Capture latency",      "capture_latency"),
    ]
    for label, key in label_map:
        pieces.append(f"<tr><td class='k'>{esc(label)}</td>"
                      f"<td class='v'>{esc(params.get(key))}</td></tr>")
    pieces.append("</table>")

    # Results table
    pieces.append("<h2>Results</h2>")
    if not rows:
        pieces.append("<p style='color:#dc2626;'>(no results — test did not complete)</p>")
    else:
        # v0.3.0: added PASS / FAIL badge column. The RFC 2544
        # binary search reports max_no_drop_pps = 0 when no rate
        # (down to the resolution_pps floor) stayed within
        # target_loss_pct. Any non-zero pps means the search found
        # a passing rate — that's our PASS/FAIL semantic, encoded as
        # a coloured badge so customer reports lead with the verdict
        # instead of forcing the reader to interpret the loss%
        # column themselves.
        pieces.append("<table class='results'><thead><tr>"
                      "<th>Frame size (B)</th>"
                      "<th>Result</th>"
                      "<th>Max no-drop pps</th>"
                      "<th>Throughput (Gbps)</th>"
                      "<th>% of line rate</th>"
                      "<th>Attempts</th>"
                      "<th>Lat p50 (µs)</th>"
                      "<th>Lat p95 (µs)</th>"
                      "<th>Lat p99 (µs)</th>"
                      "</tr></thead><tbody>")
        for entry in rows:
            lat = entry.get("latency") or {}
            pct = entry.get("pct_of_line_rate")
            pps = entry.get("max_no_drop_pps") or 0
            gbps = entry.get("max_no_drop_gbps") or 0
            # v0.3.0 PASS/FAIL — inline-styled span so the report
            # stays self-contained (no external CSS class needed).
            if int(pps) > 0:
                verdict_html = (
                    "<span style='display:inline-block; padding:2px 10px; "
                    "border-radius:10px; background:#d1fae5; color:#065f46; "
                    "font-weight:600; font-size:11px;'>PASS</span>"
                )
            else:
                verdict_html = (
                    "<span style='display:inline-block; padding:2px 10px; "
                    "border-radius:10px; background:#fee2e2; color:#991b1b; "
                    "font-weight:600; font-size:11px;'>FAIL</span>"
                )
            pieces.append(
                "<tr>"
                f"<td>{esc(entry.get('frame_size'))}</td>"
                f"<td style='text-align:center;'>{verdict_html}</td>"
                f"<td>{int(pps):,}</td>"
                f"<td>{gbps:.2f}</td>"
                f"<td>{esc(pct)}%</td>"
                f"<td>{esc(len(entry.get('attempts') or []))}</td>"
                f"<td>{fmt_lat(lat, 'p50_us')}</td>"
                f"<td>{fmt_lat(lat, 'p95_us')}</td>"
                f"<td>{fmt_lat(lat, 'p99_us')}</td>"
                "</tr>")
        pieces.append("</tbody></table>")
        # v0.3.0 summary line — count of PASS vs FAIL so the report
        # leads with the headline figure even before the operator
        # reads the table.
        n_pass = sum(1 for e in rows if int(e.get("max_no_drop_pps") or 0) > 0)
        n_total = len(rows)
        pieces.append(
            f"<p style='margin-top:6px; font-size:12px;'>"
            f"<b>{n_pass}/{n_total}</b> frame size{'s' if n_total != 1 else ''} "
            f"passed (target loss "
            f"≤ {esc(params.get('target_loss_pct'))}%)."
            f"</p>"
        )

    # Footer summary
    if rows:
        best = max(rows, key=lambda e: e.get("max_no_drop_gbps") or 0)
        pieces.append("<div class='foot'>"
                      f"Best throughput: <b>{best.get('max_no_drop_gbps')} Gbps</b> "
                      f"at frame size <b>{best.get('frame_size')} B</b>. "
                      f"Tested {len(rows)} frame size(s)."
                      "</div>")
    pieces.append("</body></html>")
    return "".join(pieces)


def show_rfc2544_dialog(parent, server_url):
    """Convenience launcher — usable from a menu action."""
    dlg = Rfc2544Dialog(parent, server_url=server_url)
    dlg.exec_()
