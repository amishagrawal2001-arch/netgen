"""Stateful TCP tab — GUI surface for the real-socket TCP traffic generator.

Mirrors what the CLI gets via `netgen-cli tcp start-*`: pick a role (client
or server), pick a protocol (raw / http), optionally wrap in TLS, fire.
A live session table below shows every running session with its counters —
conns_established, bytes_tx/rx, avg RTT, uptime — and per-row Stop.

v1 scope:
  * Roles: client + server.
  * Protocols: raw + http. (DNS / SIP deferred to v2 — they need a CLI
    flag addition too so they ship together.)
  * TLS: client (verify + SNI) and server (cert + key).
  * VRF: passed through to the worker; the API-side helper degrades
    gracefully on macOS / non-root Linux (the warning lands in
    `last_error` and the session still runs).

Backend: `server/stateful_tcp_routes.py` → `utils/stateful_tcp.py`.
This tab is a thin REST client — no socket import here, no business
logic. Structurally a sibling of `widgets/l2_emulation_tab.py`; lift
that file for the patterns we don't restate (auth-header, parent-window
URL resolver, QThread keepalive, 404-graceful unsupported mode, etc.).
"""

from __future__ import annotations

import ipaddress as _ipaddress
import logging
import os
import re
from typing import Any, Dict, List, Optional

import requests

from PyQt5.QtCore import Qt, QTimer, QThread, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QFontMetrics
from PyQt5.QtWidgets import (
    QAbstractSpinBox, QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog,
    QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout, QFrame,
    QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox,
    QPushButton, QRadioButton, QSizePolicy, QSpinBox, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

# v0.2.94: shared UX helpers landed for the Devices tab + L2 emulation
# tab — wire the same patterns here so Stateful TCP stops being the only
# session-table surface without them.
#   * capture_sort_state / restore_sort_state — sort indicator survives
#     the 3 s auto-refresh rebuild (otherwise the operator's "sort by
#     uptime" choice resets every poll).
#   * FilterOverlay — centred "No sessions" placeholder when the
#     table is empty (otherwise blank table is ambiguous: empty,
#     loading, or broken?).
from utils.table_look import add_line, set_table_look
from utils.table_sort_state import capture_sort_state, restore_sort_state
from widgets.l2_emulation_tab import (
    FilterOverlay, StatusLine, _FitScroll, _FitStack,
    _JsonPostWorker as _JsonStartWorker, _WheelScrolls, ask_again,
    chosen_server, fetch_problem, no_server_text, server_name, show_no_answer,
    start_problem,
)


logger = logging.getLogger(__name__)


def _bold_font() -> QFont:
    """A semibold font for the role / protocol badge cells."""
    f = QFont()
    f.setBold(True)
    return f


def _mono_font() -> QFont:
    f = QFont("Menlo")
    f.setStyleHint(QFont.Monospace)
    f.setPointSize(11)
    return f


# ──────────────────────────────────────────────── input validators


def _validate_ip(value: str) -> Optional[str]:
    """Return None if `value` parses as v4 or v6, else a reason string.
    Also accepts `0.0.0.0` (server bind-any) and `::` per ipaddress."""
    if not value:
        return "IP address is empty"
    try:
        _ipaddress.ip_address(value.strip())
    except (ValueError, TypeError):
        return f"'{value}' isn't a valid IP — must be IPv4 or IPv6."
    return None


def _validate_port(n: int) -> Optional[str]:
    """Return None if `n` is a usable port. 0 is rejected — the server
    treats 0 as 'pick one' for OS-allocated ephemeral, but we don't
    surface that knob in the GUI and a 0 here is almost certainly a
    leftover from a cleared field."""
    if n is None:
        return "Port is empty"
    if not (1 <= int(n) <= 65535):
        return f"Port must be between 1 and 65535 (got {n})."
    return None


def _is_loopback(ip: str) -> bool:
    """Cheap check used by the dialog's amber warning on `interval_s=0`."""
    try:
        return _ipaddress.ip_address((ip or "").strip()).is_loopback
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------- fetch worker


class _JsonFetchWorker(QThread):
    """Same shape as the L2 tab's worker — keeps the GUI thread alive
    while /api/stateful_tcp/sessions resolves. Emits
    `failed(short_msg, http_code)` so the consumer can react differently
    to 404 (server too old) vs 401/403 (auth) vs raw connect errors.
    Don't pass HTML response bodies through — Flask's 404 page would
    land in the GUI info label otherwise."""

    finished_ok = pyqtSignal(object, int)
    failed = pyqtSignal(str, int)   # short_msg, http_code (0 if no response)

    def __init__(self, url: str, timeout_s: float = 5.0):
        super().__init__()
        self._url = url
        self._timeout = timeout_s

    def run(self):
        token = os.environ.get("NETGEN_AUTH_TOKEN", "").strip()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            r = requests.get(self._url, headers=headers, timeout=self._timeout)
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}", 0)
            return
        if r.status_code != 200:
            self.failed.emit(f"HTTP {r.status_code}", r.status_code)
            return
        try:
            self.finished_ok.emit(r.json(), r.status_code)
        except Exception as exc:
            self.failed.emit(f"bad JSON: {exc}", r.status_code)


# ---------------------------------------------------------------- post worker


class _JsonPostWorker(QThread):
    """Fire-and-forget JSON POST so stop / stop-selected / stop-all
    don't block the GUI thread on a slow or hung server. Emits
    `done(http_code, short_msg)` for logging; the next 3 s poll
    surfaces the actual result in the table.

    Bug surfaced in v0.2.88 code-review finding #4: the original tab
    called requests.post(timeout=5) synchronously on the GUI thread,
    freezing the UI for up to 5 s per Stop click (worse for Stop
    selected on N rows, and 10 s for Stop all)."""

    done = pyqtSignal(int, str)   # http_code (0 on exception), short_msg ("" on success)

    def __init__(self, url: str, json_body: Optional[Dict[str, Any]] = None,
                 timeout_s: float = 5.0):
        super().__init__()
        self._url = url
        self._json = json_body if json_body is not None else {}
        self._timeout = timeout_s

    def run(self):
        token = os.environ.get("NETGEN_AUTH_TOKEN", "").strip()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            r = requests.post(self._url, json=self._json,
                              headers=headers, timeout=self._timeout)
        except Exception as exc:
            self.done.emit(0, f"{type(exc).__name__}: {exc}")
            return
        err = "" if r.status_code == 200 else f"HTTP {r.status_code}"
        try:
            # Said with a 200 as well.
            if not err and r.json().get("stopped") is False:
                err = "The server has no such session."
        except Exception:
            pass
        self.done.emit(r.status_code, err)


# ====================================================================
# Config dialog
# ====================================================================


class _StatefulTcpConfigDialog(QDialog):
    """One dialog, two role-specific field sets, one shown at a time.
    Common settings (protocol, duration, TLS toggle) sit above; the
    matching client- or server-only form shows below. TLS expands an
    extra group inline. Returns the start-body dict via
    `accepted_payload()` after exec_().

    The payload has shape `{"role": "client"|"server", "body": {...}}`.
    The tab pumps that through to `/api/stateful_tcp/start` with `role`
    embedded in the body — that matches the existing CLI wrapper at
    netgen_cli.py:cmd_tcp.
    """

    PROTOCOLS = [
        ("raw",  "Raw — N bytes payload, optional echo"),
        ("http", "HTTP/1.1 — POST framed, status-code binned"),
    ]

    def __init__(self, parent=None, server: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Start stateful-TCP session")
        # v0.5.353 (audit ui-cramp): _cli_vrf placeholder is 82 chars
        # ("optional — Linux VRF / iface (no-op on macOS, falls
        # back to default routing table)"). At 560px the tail is
        # clipped. Bump so the longest field fits.
        self.setMinimumWidth(760)
        self._payload: Optional[Dict[str, Any]] = None
        self._fitted = 0                # the height that _fit() gave

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(10)

        # Header.
        hdr = QLabel("Start stateful-TCP session"
                     + (f" on {server}" if server else ""))
        hdr.setTextFormat(Qt.PlainText)
        hdr.setStyleSheet(
            "font-size: 15px; font-weight: 600; color: #0f172a;"
        )
        outer.addWidget(hdr)
        sub = QLabel(
            "Pick a role and protocol. Sessions complete real TCP "
            "handshakes — middleboxes / NAT / proxies see actual "
            "connection state."
        )
        sub.setStyleSheet("color: #64748b; font-size: 11px;")
        sub.setWordWrap(True)
        outer.addWidget(sub)

        # The fields scroll where the screen is too low for them; the
        # buttons stay in view.
        body = QWidget()
        fields = QVBoxLayout(body)
        fields.setContentsMargins(0, 0, 0, 0)
        fields.setSpacing(10)

        # ── Role selector ────────────────────────────────────────────
        role_box = QGroupBox("Role")
        role_lay = QHBoxLayout(role_box)
        role_lay.setContentsMargins(10, 6, 10, 6)
        self._role_client = QRadioButton("Client (drive traffic at a target)")
        self._role_server = QRadioButton("Server (listen for incoming connections)")
        self._role_client.setChecked(True)
        role_group = QButtonGroup(self)
        role_group.addButton(self._role_client)
        role_group.addButton(self._role_server)
        self._role_client.toggled.connect(self._on_role_changed)
        role_lay.addWidget(self._role_client)
        role_lay.addWidget(self._role_server)
        role_lay.addStretch(1)
        fields.addWidget(role_box)

        # ── Common settings ──────────────────────────────────────────
        common_box = QGroupBox("Common")
        common_form = QFormLayout(common_box)
        common_form.setLabelAlignment(Qt.AlignRight)

        self._proto_combo = QComboBox()
        for key, label in self.PROTOCOLS:
            self._proto_combo.addItem(label, key)
        self._proto_combo.currentIndexChanged.connect(self._on_protocol_changed)
        common_form.addRow("Protocol:", self._proto_combo)

        self._tls_check = QCheckBox("Wrap connection in TLS")
        self._tls_check.toggled.connect(self._on_tls_toggled)
        common_form.addRow("TLS:", self._tls_check)

        fields.addWidget(common_box)

        # ── Role-specific stack ──────────────────────────────────────
        self._role_stack = _FitStack()
        self._role_stack.addWidget(self._build_client_panel())   # idx 0
        self._role_stack.addWidget(self._build_server_panel())   # idx 1
        fields.addWidget(self._role_stack)

        # ── TLS group (hidden when checkbox is off) ──────────────────
        self._tls_group = self._build_tls_group()
        self._tls_group.setVisible(False)
        fields.addWidget(self._tls_group)
        fields.addStretch(1)
        self._scroll = _FitScroll(body)
        outer.addWidget(self._scroll, 1)
        self._wheel = _WheelScrolls(self)
        for kind in (QAbstractSpinBox, QComboBox):
            for field in body.findChildren(kind):
                # The usual policy gives the focus to what the wheel is over.
                field.setFocusPolicy(Qt.StrongFocus)
                field.installEventFilter(self._wheel)

        # ── Buttons ──────────────────────────────────────────────────
        btns = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel
        )
        btns.button(QDialogButtonBox.Ok).setText("Start")
        btns.accepted.connect(self._on_accept)
        btns.rejected.connect(self.reject)
        outer.addWidget(btns)

        # Initial visibility wiring.
        self._on_role_changed()
        self._on_protocol_changed()

    # ----- panel builders ---------------------------------------------

    def _build_client_panel(self) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)
        form.setLabelAlignment(Qt.AlignRight)
        form.setContentsMargins(0, 4, 0, 4)

        self._cli_dst_ip = QLineEdit()
        self._cli_dst_ip.setPlaceholderText("10.0.0.5  (or 127.0.0.1 for loopback)")
        self._cli_dst_ip.textChanged.connect(self._update_loopback_warning)
        form.addRow("Destination IP:", self._cli_dst_ip)

        self._cli_dst_port = QSpinBox()
        self._cli_dst_port.setRange(1, 65535)
        self._cli_dst_port.setValue(5001)
        form.addRow("Destination port:", self._cli_dst_port)

        self._cli_src_ip = QLineEdit()
        self._cli_src_ip.setPlaceholderText("optional — pin client source IP")
        form.addRow("Source IP:", self._cli_src_ip)

        self._cli_vrf = QLineEdit()
        self._cli_vrf.setPlaceholderText(
            "optional — Linux VRF / iface (no-op on macOS, falls back to "
            "default routing table)"
        )
        form.addRow("VRF:", self._cli_vrf)

        self._cli_duration = QDoubleSpinBox()
        self._cli_duration.setRange(0.1, 86400.0)
        self._cli_duration.setSuffix(" s")
        self._cli_duration.setValue(30.0)
        form.addRow("Duration:", self._cli_duration)

        self._cli_payload = QSpinBox()
        self._cli_payload.setRange(0, 1024 * 1024)
        self._cli_payload.setValue(1024)
        self._cli_payload.setSuffix(" B")
        form.addRow("Payload bytes:", self._cli_payload)

        self._cli_concurrency = QSpinBox()
        self._cli_concurrency.setRange(1, 256)
        self._cli_concurrency.setValue(1)
        form.addRow("Concurrency:", self._cli_concurrency)

        self._cli_interval = QDoubleSpinBox()
        self._cli_interval.setRange(0.0, 60.0)
        self._cli_interval.setDecimals(3)
        self._cli_interval.setValue(0.0)
        self._cli_interval.setSuffix(" s")
        self._cli_interval.valueChanged.connect(self._update_loopback_warning)
        form.addRow("Interval per conn:", self._cli_interval)

        # Loopback / TIME_WAIT warning — non-blocking amber. Wired to
        # both `dst_ip` and `interval_s` changes; surfaces the bug
        # documented in API_GUIDE §8 → "Loopback testing caveat".
        self._loopback_warn = QLabel("")
        self._loopback_warn.setWordWrap(True)
        self._loopback_warn.setStyleSheet(
            "color: #b45309; background: #fef3c7; border: 1px solid #fde68a; "
            "border-radius: 4px; padding: 4px 8px; font-size: 11px;"
        )
        self._loopback_warn.setVisible(False)
        form.addRow("", self._loopback_warn)

        self._cli_expect_echo = QCheckBox("Expect echo (recv & count response)")
        self._cli_expect_echo.setChecked(True)
        form.addRow("", self._cli_expect_echo)

        self._cli_connect_timeout = QDoubleSpinBox()
        self._cli_connect_timeout.setRange(0.1, 120.0)
        self._cli_connect_timeout.setValue(5.0)
        self._cli_connect_timeout.setSuffix(" s")
        form.addRow("Connect timeout:", self._cli_connect_timeout)

        return w

    def _build_server_panel(self) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)
        form.setLabelAlignment(Qt.AlignRight)
        form.setContentsMargins(0, 4, 0, 4)

        self._srv_listen_ip = QLineEdit("0.0.0.0")
        self._srv_listen_ip.setPlaceholderText("0.0.0.0  (bind any) — or a specific local IP")
        form.addRow("Listen IP:", self._srv_listen_ip)

        self._srv_listen_port = QSpinBox()
        self._srv_listen_port.setRange(1, 65535)
        self._srv_listen_port.setValue(5001)
        form.addRow("Listen port:", self._srv_listen_port)

        self._srv_vrf = QLineEdit()
        self._srv_vrf.setPlaceholderText("optional — Linux VRF / iface")
        form.addRow("VRF:", self._srv_vrf)

        self._srv_mode = QComboBox()
        self._srv_mode.addItems(["echo", "discard"])
        self._srv_mode.setToolTip(
            "echo: read full client message, write it back (pairs with "
            "client expect_echo). discard: drain & close — useful when "
            "the client is measuring tx throughput in isolation."
        )
        form.addRow("Mode:", self._srv_mode)

        self._srv_response_bytes = QSpinBox()
        self._srv_response_bytes.setRange(0, 1024 * 1024)
        self._srv_response_bytes.setValue(1024)
        self._srv_response_bytes.setSuffix(" B")
        self._srv_response_bytes.setToolTip(
            "HTTP body size when protocol=http. Ignored for protocol=raw."
        )
        form.addRow("Response bytes (HTTP):", self._srv_response_bytes)

        return w

    def _build_tls_group(self) -> QGroupBox:
        box = QGroupBox("TLS")
        form = QFormLayout(box)
        form.setLabelAlignment(Qt.AlignRight)

        # NOTE on visibility: every row hides BOTH its label and its
        # field-or-wrapper-QWidget together. QFormLayout auto-creates
        # an internal QLabel when you pass a string as the first arg
        # to addRow(); we never get a handle to that label, so hiding
        # only the field leaves the label dangling. Capturing the label
        # as an explicit QLabel (and the field-or-wrap as a QWidget)
        # is the only reliable way to hide a row end-to-end across
        # PyQt5 versions. The cert/key Browse buttons live INSIDE the
        # cert_wrap/key_wrap QWidgets — hiding the wrap hides the
        # buttons too (vs hiding just the inner QLineEdit, which left
        # the Browse buttons floating). Bug surfaced by the v0.2.88
        # GUI smoke + code-review findings #3 + #6.

        # Client-side TLS fields ----
        self._tls_verify_label = QLabel("")
        self._tls_verify = QCheckBox(
            "Verify cert + hostname (defaults off for self-signed test certs)"
        )
        form.addRow(self._tls_verify_label, self._tls_verify)

        self._tls_sni_label = QLabel("SNI hostname:")
        self._tls_sni = QLineEdit()
        self._tls_sni.setPlaceholderText("optional — SNI / hostname check (defaults to dst-ip)")
        form.addRow(self._tls_sni_label, self._tls_sni)

        # Server-side TLS fields ----
        cert_row = QHBoxLayout()
        self._tls_cert = QLineEdit()
        self._tls_cert.setPlaceholderText("/path/on/the/server/cert.pem  (empty: the server makes one)")
        cert_browse = QPushButton("Browse…")
        cert_browse.clicked.connect(
            lambda: self._browse_file(self._tls_cert, "Choose cert PEM")
        )
        cert_row.addWidget(self._tls_cert, 1)
        cert_row.addWidget(cert_browse)
        self._tls_cert_wrap = QWidget(); self._tls_cert_wrap.setLayout(cert_row)
        self._tls_cert_label = QLabel("Cert (server):")
        form.addRow(self._tls_cert_label, self._tls_cert_wrap)

        key_row = QHBoxLayout()
        self._tls_key = QLineEdit()
        self._tls_key.setPlaceholderText("/path/on/the/server/key.pem  (empty: the server makes one)")
        key_browse = QPushButton("Browse…")
        key_browse.clicked.connect(
            lambda: self._browse_file(self._tls_key, "Choose key PEM")
        )
        key_row.addWidget(self._tls_key, 1)
        key_row.addWidget(key_browse)
        self._tls_key_wrap = QWidget(); self._tls_key_wrap.setLayout(key_row)
        self._tls_key_label = QLabel("Key (server):")
        form.addRow(self._tls_key_label, self._tls_key_wrap)

        return box

    # ----- live UX wiring ---------------------------------------------

    def showEvent(self, event):
        super().showEvent(event)
        self._fit()

    def _fit(self) -> None:
        """As high as the fields need, but never higher than the screen. A
        height that the user chose only grows."""
        if not self.isVisible():
            return
        self._scroll.widget().layout().activate()
        self._scroll.updateGeometry()
        self.layout().activate()
        screen = self._screen()
        need = min(self.sizeHint().height(), screen.height() - 60)
        if self.height() < need or self.height() == self._fitted:
            self.resize(self.width(), need)
            self._fitted = need
        over = self.frameGeometry().bottom() - screen.bottom()
        if over > 0:
            self.move(self.x(), max(screen.top(), self.y() - over))

    def _screen(self):
        return QApplication.desktop().availableGeometry(self)

    def _on_role_changed(self, *_):
        is_client = self._role_client.isChecked()
        self._role_stack.setCurrentIndex(0 if is_client else 1)
        # Toggle client-only TLS rows (label + field together — both
        # captured in _build_tls_group for this purpose).
        for w in (self._tls_verify_label, self._tls_verify,
                  self._tls_sni_label, self._tls_sni):
            w.setVisible(is_client)
        # Toggle server-only TLS rows. cert_wrap / key_wrap are the
        # QWidget containers that hold both the QLineEdit AND the
        # "Browse…" button — hide the wrap so the Browse buttons hide
        # with the inputs (bug surfaced in GUI smoke of v0.2.88).
        for w in (self._tls_cert_label, self._tls_cert_wrap,
                  self._tls_key_label, self._tls_key_wrap):
            w.setVisible(not is_client)
        # Reset visibility of the loopback warning when switching to
        # server (it only applies to client).
        if not is_client:
            self._loopback_warn.setVisible(False)
        else:
            self._update_loopback_warning()
        self._fit()

    def _on_protocol_changed(self, *_):
        proto = self._proto_combo.currentData()
        # response_bytes is only meaningful for HTTP server; grey it out
        # for raw so the operator doesn't mistake it for a noop knob.
        self._srv_response_bytes.setEnabled(proto == "http")

    def _on_tls_toggled(self, on: bool):
        self._tls_group.setVisible(on)
        # Re-apply role visibility — switching TLS on after a role
        # change needs to refresh which TLS rows show.
        self._on_role_changed()

    def _update_loopback_warning(self, *_):
        if not self._role_client.isChecked():
            self._loopback_warn.setVisible(False)
            return
        dst = self._cli_dst_ip.text().strip()
        interval = self._cli_interval.value()
        if _is_loopback(dst) and interval < 0.005:
            self._loopback_warn.setText(
                "⚠ Loopback + interval=0 will exhaust the kernel "
                "ephemeral-port range within seconds (EADDRNOTAVAIL). "
                "Set interval to ≥ 0.02 s for loopback runs."
            )
            self._loopback_warn.setVisible(True)
        else:
            self._loopback_warn.setVisible(False)
        self._fit()

    def _browse_file(self, target: QLineEdit, caption: str):
        path, _ = QFileDialog.getOpenFileName(
            self, caption, "", "PEM files (*.pem *.crt *.key);;All files (*)"
        )
        if path:
            target.setText(path)

    # ----- accept / payload assembly ----------------------------------

    def _on_accept(self):
        is_client = self._role_client.isChecked()
        proto = self._proto_combo.currentData()
        tls = self._tls_check.isChecked()

        def _reject(reason: str) -> None:
            QMessageBox.warning(self, "Invalid input", reason)

        if is_client:
            dst_ip = self._cli_dst_ip.text().strip()
            err = _validate_ip(dst_ip)
            if err:
                _reject(f"Destination IP: {err}")
                return
            err = _validate_port(self._cli_dst_port.value())
            if err:
                _reject(f"Destination port: {err}")
                return
            src_ip = self._cli_src_ip.text().strip()
            if src_ip:
                err = _validate_ip(src_ip)
                if err:
                    _reject(f"Source IP: {err}")
                    return
            body: Dict[str, Any] = {
                "role": "client",
                "dst_ip": dst_ip,
                "dst_port": self._cli_dst_port.value(),
                "duration_s": self._cli_duration.value(),
                "payload_bytes": self._cli_payload.value(),
                "concurrency": self._cli_concurrency.value(),
                "interval_s": self._cli_interval.value(),
                "expect_echo": self._cli_expect_echo.isChecked(),
                "connect_timeout_s": self._cli_connect_timeout.value(),
                "protocol": proto,
                "tls": tls,
            }
            if src_ip:
                body["src_ip"] = src_ip
            vrf = self._cli_vrf.text().strip()
            if vrf:
                body["vrf"] = vrf
            if tls:
                body["tls_verify"] = self._tls_verify.isChecked()
                sni = self._tls_sni.text().strip()
                if sni:
                    body["tls_server_hostname"] = sni
        else:
            listen_ip = self._srv_listen_ip.text().strip()
            err = _validate_ip(listen_ip)
            if err:
                _reject(f"Listen IP: {err}")
                return
            err = _validate_port(self._srv_listen_port.value())
            if err:
                _reject(f"Listen port: {err}")
                return
            if tls:
                cert = self._tls_cert.text().strip()
                key = self._tls_key.text().strip()
                if bool(cert) != bool(key):
                    _reject(
                        "Give both the certificate and its key, as they are "
                        "on the server, or neither: the server then makes a "
                        "certificate of its own."
                    )
                    return
                # NOTE: we deliberately do NOT os.path.isfile() the
                # cert/key paths here — those paths are read by the
                # netgen-server, not by the GUI host. Anyone running
                # the client on a workstation against a remote server
                # would have valid server-side paths rejected with
                # false-positive "file not found" errors. The server
                # is the authoritative validator; its response surfaces
                # in the dialog via the existing non-200 branch below.
                # (Bug surfaced by v0.2.88 code-review finding #1.)
            body = {
                "role": "server",
                "listen_ip": listen_ip,
                "listen_port": self._srv_listen_port.value(),
                "mode": self._srv_mode.currentText(),
                "protocol": proto,
                "tls": tls,
            }
            if proto == "http":
                body["response_bytes"] = self._srv_response_bytes.value()
            vrf = self._srv_vrf.text().strip()
            if vrf:
                body["vrf"] = vrf
            if tls:
                body["tls_cert"] = self._tls_cert.text().strip()
                body["tls_key"] = self._tls_key.text().strip()

        self._payload = {"role": ("client" if is_client else "server"),
                         "body": body}
        self.accept()

    def accepted_payload(self) -> Optional[Dict[str, Any]]:
        return self._payload


# ====================================================================
# Main tab
# ====================================================================


class StatefulTcpTab(QWidget):
    """Stateful-TCP session manager.

    Exposes the `/api/stateful_tcp/*` REST surface as a GUI tab — same
    UX shape as L2 Emulation: action bar → Start dialog → session table
    that polls every 3 s. Per-row Stop, Stop selected, Stop all.
    """

    POLL_INTERVAL_MS = 3000

    # Column order: glance-first (status / role / protocol / target),
    # then numerics aligned right, then long opaque SID, then per-row
    # Stop. An error can be 200 chars, so all of it is in the tooltips and
    # the column is there only while a session has one.
    COLUMNS = [
        "Status", "Role", "Protocol", "Target",
        "Conns", "Bytes TX", "Bytes RX", "Avg RTT", "Uptime",
        "Session ID", "Last Error", "",
    ]
    COL_STATUS, COL_ROLE, COL_PROTO, COL_TARGET = 0, 1, 2, 3
    COL_CONNS, COL_TX, COL_RX, COL_RTT, COL_UPTIME = 4, 5, 6, 7, 8
    COL_SID, COL_ERR, COL_ACTION = 9, 10, 11

    _EMPTY_TEXT = (
        "No stateful-TCP sessions running.\n\n"
        "Click ‘Start session…’ to launch a client or server,\n"
        "or open Help → Capabilities → Stateful TCP for the workflow guide.")

    # Two-tone role badge — client = blue, server = violet. Matches the
    # L2 tab's per-protocol colour convention without being noisy.
    _ROLE_COLORS = {
        "client": "#2563eb",
        "server": "#7c3aed",
    }
    _PROTO_COLORS = {
        "raw":  "#334155",
        "http": "#0891b2",
        "dns":  "#16a34a",   # accepted via API even if dialog hides it
        "sip":  "#db2777",
    }

    def __init__(self, parent_window):
        super().__init__(parent_window)
        self._parent_window = parent_window
        self._fetch_worker: Optional[QThread] = None
        self._sessions_cache: List[Dict[str, Any]] = []
        self._fetch_url = ""            # the server of the fetch under way
        self._shown_url = ""            # the server whose rows are shown
        self._stopping: set = set()     # sessions whose Stop has no answer yet
        self._unsupported: bool = False
        self._unsupported_reason: str = ""

        outer = QVBoxLayout(self)
        outer.setContentsMargins(2, 2, 2, 2)
        outer.setSpacing(0)

        # ── Action bar ────────────────────────────────────────────────
        action_bar = QFrame()
        action_bar.setStyleSheet(
            "QFrame { background-color: #f3f4f6; "
            "border: 1px solid #e5e7eb; border-bottom: none; }"
        )
        bar = QHBoxLayout(action_bar)
        bar.setContentsMargins(6, 0, 6, 0)
        bar.setSpacing(6)

        _BTN_H = 24
        self._start_btn = QPushButton("Start session…")
        self._start_btn.setCursor(Qt.PointingHandCursor)
        self._start_btn.setFixedHeight(_BTN_H)
        self._start_btn.setStyleSheet(
            "QPushButton { background-color: #16a34a; color: white; "
            "font-weight: 600; padding: 0 14px; border-radius: 5px; } "
            "QPushButton:hover { background-color: #15803d; }"
        )
        self._start_btn.clicked.connect(self._on_start_clicked)
        bar.addWidget(self._start_btn)

        _neutral_css = (
            "QPushButton { background-color: #ffffff; color: #334155; "
            "border: 1px solid #cbd5e1; padding: 0 12px; border-radius: 5px; } "
            "QPushButton:hover { background-color: #f1f5f9; border-color: #94a3b8; } "
            "QPushButton:disabled { color: #cbd5e1; border-color: #e5e7eb; }"
        )
        _danger_css = (
            "QPushButton { background-color: #ffffff; color: #b91c1c; "
            "border: 1px solid #fca5a5; padding: 0 12px; border-radius: 5px; } "
            "QPushButton:hover { background-color: #fef2f2; }"
        )

        self._stop_btn = QPushButton("Stop selected")
        self._stop_btn.setCursor(Qt.PointingHandCursor)
        self._stop_btn.setFixedHeight(_BTN_H)
        self._stop_btn.setStyleSheet(_neutral_css)
        self._stop_btn.clicked.connect(self._on_stop_selected)
        bar.addWidget(self._stop_btn)

        self._stop_all_btn = QPushButton("Stop all")
        self._stop_all_btn.setCursor(Qt.PointingHandCursor)
        self._stop_all_btn.setFixedHeight(_BTN_H)
        self._stop_all_btn.setStyleSheet(_danger_css)
        self._stop_all_btn.setToolTip(
            "Stop every stateful-TCP session on this server."
        )
        self._stop_all_btn.clicked.connect(self._on_stop_all)
        bar.addWidget(self._stop_all_btn)

        self._refresh_btn = QPushButton("Refresh")
        self._refresh_btn.setCursor(Qt.PointingHandCursor)
        self._refresh_btn.setFixedHeight(_BTN_H)
        self._refresh_btn.setStyleSheet(_neutral_css)
        self._refresh_btn.clicked.connect(self.refresh)
        bar.addWidget(self._refresh_btn)

        self._info_label = StatusLine()
        self._info_label.setStyleSheet("color: #6b7280; font-size: 11px;")
        self._info_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        bar.addStretch(0)       # what the line and the filter do not need
        bar.addWidget(self._info_label)

        self._filter_edit = QLineEdit()
        self._filter_edit.setPlaceholderText("Filter: role / protocol / target / sid…")
        self._filter_edit.setFixedHeight(_BTN_H)
        self._filter_edit.setMinimumWidth(120)
        self._filter_edit.setMaximumWidth(240)
        self._filter_edit.setSizePolicy(QSizePolicy.Expanding,
                                        QSizePolicy.Fixed)
        self._filter_edit.setStyleSheet(
            "QLineEdit { border: 1px solid #cbd5e1; border-radius: 4px; "
            "padding: 2px 6px; }"
        )
        self._filter_edit.textChanged.connect(self._apply_session_filter)
        bar.addWidget(self._filter_edit, 1)

        self._count_chip = QLabel("—")
        self._count_chip.setAlignment(Qt.AlignCenter)
        self._set_count_chip(0, 0)
        bar.addWidget(self._count_chip)

        add_line(outer, action_bar)

        # ── Session table ─────────────────────────────────────────────
        self._table = QTableWidget(0, len(self.COLUMNS))
        self._table.setWordWrap(False)  # else cut at a hyphen or a colon
        self._table.setHorizontalHeaderLabels(self.COLUMNS)
        self._table.setEditTriggers(QTableWidget.NoEditTriggers)
        self._table.setSelectionBehavior(QTableWidget.SelectRows)
        self._table.setSelectionMode(QTableWidget.ExtendedSelection)
        set_table_look(self._table)
        # Qt starts with 0, as if the user had sorted by Status.
        self._table.horizontalHeader().setSortIndicator(-1, Qt.AscendingOrder)
        # No wider than these texts need: the Stop button and the last error
        # have to fit in as well.
        plain, bold = self.font(), _bold_font()
        for col, most, widest, font in (
            (self.COL_STATUS, 96, "● Running", plain),
            (self.COL_ROLE, 70, "SERVER", bold),
            (self.COL_PROTO, 86, "HTTP+TLS", bold),
            (self.COL_TARGET, 170, "192.168.100.100:5001", plain),
            (self.COL_CONNS, 80, "999,999", plain),
            (self.COL_TX, 92, "1023.9 MB", plain),
            (self.COL_RX, 92, "1023.9 MB", plain),
            (self.COL_RTT, 84, "999.99 ms", plain),
            (self.COL_UPTIME, 84, "9h 59m 59s", plain),
            (self.COL_SID, 132, "0a1b2c3d-4…", _mono_font()),
        ):
            self._table.setColumnWidth(col, min(
                most, QFontMetrics(font).horizontalAdvance(widest) + 10))
        self._table.setColumnWidth(self.COL_ACTION, 60)
        self._table.horizontalHeader().setMinimumSectionSize(60)
        self._table.horizontalHeader().setSectionResizeMode(
            self.COL_ERR, QHeaderView.Stretch)
        self._show_errors(False)
        # Right-align numeric headers to sit over right-aligned values.
        for col in (self.COL_CONNS, self.COL_TX, self.COL_RX,
                    self.COL_RTT, self.COL_UPTIME):
            hi = self._table.horizontalHeaderItem(col)
            if hi is not None:
                hi.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self._table.setToolTip(
            "Hover the Status cell of any row to see the full counter "
            "breakdown (protocol-specific bins + last_error). The bytes "
            "columns are formatted (KB / MB) — exact values are in the "
            "tooltip too."
        )
        outer.addWidget(self._table, 1)

        # ── Empty-state overlay ───────────────────────────────────────
        # Centred placeholder when the table has 0 rows. The overlay
        # auto-hides as soon as the first session arrives and reappears
        # when the last session stops, driven by the table's model
        # signals. Matches the v0.2.89 pattern on Devices sub-tabs.
        self._empty_overlay = FilterOverlay(self._table, self._EMPTY_TEXT)

        # ── Poll timer ────────────────────────────────────────────────
        self._timer = QTimer()
        self._timer.setInterval(self.POLL_INTERVAL_MS)
        self._timer.timeout.connect(self.refresh)
        self._timer.start()
        QTimer.singleShot(300, self.refresh)

    # ------------------------------------------------------------------
    def _get_server_url(self) -> Optional[str]:
        return chosen_server(self._parent_window)

    # ------------------------------------------------------------------
    def refresh(self):
        """Pull /api/stateful_tcp/sessions and re-render the table."""
        url = self._get_server_url()
        if not url:
            self._show_no_server()
            return
        try:
            if self._fetch_worker is not None and self._fetch_worker.isRunning():
                return
        except RuntimeError:
            self._fetch_worker = None

        worker = _JsonFetchWorker(
            f"{url}/api/stateful_tcp/sessions", timeout_s=3.0
        )
        # Mirror the L2 tab's keepalive pin — prevents the PyQt5 5.15.11
        # + Python 3.14 QThread teardown race. See
        # utils/qthread_keepalive.py.
        try:
            from utils.qthread_keepalive import keep
            keep(worker)
        except Exception:
            pass
        worker.finished_ok.connect(self._on_refresh_ok)
        worker.failed.connect(self._on_refresh_failed)
        worker.finished.connect(self._on_worker_finished)
        self._fetch_worker = worker
        self._fetch_url = url
        worker.start()

    def _show_no_server(self) -> None:
        if self._shown_url:
            # The rows are those of a server that is not chosen any more.
            self._shown_url = ""
            self._sessions_cache = []
            self._render_sessions([])
            self._exit_unsupported_mode()
        self._set_count_chip(0, 0)
        text = no_server_text(self._parent_window)
        self._info_label.setStyleSheet("color: #6b7280; font-size: 11px;")
        self._info_label.setText(text)
        self._empty_overlay.set_message(text)

    def _on_worker_finished(self):
        # Just clear the guard; lifetime is owned by the keepalive
        # registry. See L2 tab's note for why we don't deleteLater().
        self._fetch_worker = None

    def _other_server(self) -> bool:
        """True if another server was chosen while this one answered."""
        if not self._fetch_url or self._fetch_url == self._get_server_url():
            return False
        QTimer.singleShot(0, self.refresh)
        return True

    def _rows_url(self) -> Optional[str]:
        """The server whose rows are shown. After a click on another server
        in the tree that is not the chosen one until its answer is there."""
        return self._shown_url or self._get_server_url()

    def _on_refresh_ok(self, payload, _code: int):
        if self._other_server():
            return
        self._shown_url = self._fetch_url
        self._empty_overlay.set_message(self._EMPTY_TEXT)
        sessions = (payload or {}).get("sessions") or []
        self._sessions_cache = sessions
        self._render_sessions(sessions)
        running = sum(1 for s in sessions if s.get("running"))
        self._set_count_chip(running, len(sessions))
        self._info_label.setText("")
        self._info_label.setStyleSheet("color: #6b7280; font-size: 11px;")
        self._exit_unsupported_mode()

    def _set_count_chip(self, running: int, total: int):
        if running > 0:
            bg, fg, dot = "#dcfce7", "#166534", "#16a34a"
        elif total > 0:
            bg, fg, dot = "#f1f5f9", "#475569", "#94a3b8"
        else:
            bg, fg, dot = "#f1f5f9", "#94a3b8", "#cbd5e1"
        self._count_chip.setText(
            f"<span style='color:{dot};'>●</span> "
            f"<b>{running}</b> running · {total} total"
        )
        self._count_chip.setTextFormat(Qt.RichText)
        self._count_chip.setStyleSheet(
            f"background: {bg}; color: {fg}; font-size: 11px; "
            f"padding: 2px 10px; border-radius: 9px;"
        )
        self._count_chip.setToolTip("")

    def _on_refresh_failed(self, msg: str, http_code: int):
        if self._other_server():
            return
        if self._shown_url != self._fetch_url:
            # The rows are still those of the server shown before.
            self._shown_url = self._fetch_url
            self._sessions_cache = []
            self._render_sessions([])
            self._exit_unsupported_mode()
        show_no_answer(self._count_chip, http_code)
        self._empty_overlay.set_message(
            "It is not known what runs on this server"
            + (": it does not answer." if not http_code else "."))
        if http_code == 404:
            self._enter_unsupported_mode(
                "Server doesn't expose /api/stateful_tcp/* — upgrade "
                "netgen-server to a build that includes the stateful-TCP "
                "blueprint."
            )
            return
        if http_code in (401, 403):
            self._info_label.setStyleSheet("color: #b45309; font-size: 11px;")
            self._info_label.setText(
                f"Auth failed ({http_code}). Set NETGEN_AUTH_TOKEN "
                "(operator or admin role) and restart the client."
            )
            return
        self._info_label.setStyleSheet("color: #b45309; font-size: 11px;")
        self._info_label.setText(fetch_problem(http_code), msg)

    def _enter_unsupported_mode(self, reason: str):
        self._unsupported_reason = reason
        self._info_label.setStyleSheet("color: #b45309; font-size: 11px;")
        self._info_label.setText(reason)
        self._count_chip.setText("unavailable")
        self._count_chip.setStyleSheet(
            "background: #fef3c7; color: #b45309; font-size: 11px; "
            "padding: 2px 10px; border-radius: 9px;"
        )
        self._count_chip.setToolTip("")
        if getattr(self, "_unsupported", False):
            return
        self._unsupported = True
        self._start_btn.setToolTip(reason)
        try:
            self._timer.setInterval(60_000)
        except Exception:
            pass
        self._render_sessions([])

    def _exit_unsupported_mode(self):
        if not getattr(self, "_unsupported", False):
            return
        self._unsupported = False
        self._unsupported_reason = ""
        self._start_btn.setToolTip("")
        try:
            self._timer.setInterval(self.POLL_INTERVAL_MS)
        except Exception:
            pass

    # ----- formatters --------------------------------------------------

    @staticmethod
    def _fmt_count(n) -> str:
        try:
            return f"{int(n):,}"
        except (TypeError, ValueError):
            return str(n)

    @staticmethod
    def _fmt_bytes(n) -> str:
        try:
            b = float(n)
        except (TypeError, ValueError):
            return str(n)
        for unit in ("B", "KB", "MB", "GB"):
            if b < 1024.0:
                return f"{int(b)} {unit}" if unit == "B" else f"{b:.1f} {unit}"
            b /= 1024.0
        return f"{b:.1f} TB"

    @staticmethod
    def _fmt_uptime(s) -> str:
        try:
            total = int(float(s))
        except (TypeError, ValueError):
            return "—"
        if total <= 0:
            return "0s"
        h, rem = divmod(total, 3600)
        m, sec = divmod(rem, 60)
        if h:
            return f"{h}h {m}m {sec}s"
        if m:
            return f"{m}m {sec}s"
        return f"{sec}s"

    @staticmethod
    def _fmt_rtt_ms(counters: Dict[str, Any]) -> str:
        """Prefer kernel RTT (TCP_INFO) when populated — it's more
        precise than the userspace average. Both default to 0 off-Linux
        or when no samples have landed yet."""
        krtt_us = counters.get("avg_kernel_rtt_us") or 0
        if krtt_us:
            return f"{(krtt_us / 1000.0):.2f} ms"
        rtt_ms = counters.get("avg_rtt_ms") or 0
        if rtt_ms:
            return f"{rtt_ms:.2f} ms"
        return "—"

    def _build_target_label(self, sess: Dict[str, Any]) -> str:
        """`<ip>:<port>` for whichever role this session is."""
        cfg = sess.get("config") or {}
        role = (sess.get("role") or "").lower()
        if role == "server":
            return f"{cfg.get('listen_ip', '?')}:{cfg.get('listen_port', '?')}"
        return f"{cfg.get('dst_ip', '?')}:{cfg.get('dst_port', '?')}"

    def _build_status_tooltip(self, sess: Dict[str, Any]) -> str:
        """Full breakdown for the Status cell tooltip — the place where
        every protocol-specific counter bin and last_error surface."""
        c = sess.get("counters") or {}
        cfg = sess.get("config") or {}
        proto = (sess.get("protocol") or cfg.get("protocol") or "raw").lower()
        lines = [
            f"conns_attempted={self._fmt_count(c.get('conns_attempted', 0))}",
            f"conns_established={self._fmt_count(c.get('conns_established', 0))}",
            f"conns_failed={self._fmt_count(c.get('conns_failed', 0))}",
            f"bytes_tx={self._fmt_bytes(c.get('bytes_tx', 0))}  bytes_rx={self._fmt_bytes(c.get('bytes_rx', 0))}",
            f"handshake_ms={c.get('avg_handshake_ms', 0):.2f}  rtt_ms={c.get('avg_rtt_ms', 0):.2f} (n={c.get('rtt_samples', 0)})",
        ]
        if c.get("kernel_rtt_samples"):
            lines.append(
                f"kernel_rtt_us={c.get('avg_kernel_rtt_us', 0):.0f} "
                f"(TCP_INFO, n={c.get('kernel_rtt_samples', 0)})"
            )
        if c.get("retransmits_total"):
            lines.append(f"retransmits_total={c.get('retransmits_total')}")
        if proto == "http":
            lines.append(
                f"http: 2xx={c.get('http_status_2xx', 0)} "
                f"other={c.get('http_status_other', 0)}"
            )
        elif proto == "dns":
            lines.append(
                f"dns: noerror={c.get('dns_noerror', 0)} "
                f"nxdomain={c.get('dns_nxdomain', 0)} "
                f"servfail={c.get('dns_servfail', 0)} "
                f"other={c.get('dns_other', 0)}"
            )
        elif proto == "sip":
            lines.append(
                f"sip: 2xx={c.get('sip_2xx', 0)} 3xx={c.get('sip_3xx', 0)} "
                f"4xx={c.get('sip_4xx', 0)} 5xx={c.get('sip_5xx', 0)} "
                f"other={c.get('sip_other', 0)}"
            )
        err = c.get("last_error") or ""
        if err:
            lines.append(f"last_error: {err}")
        return "\n".join(lines)

    @staticmethod
    def _is_failing(sess: Dict[str, Any]) -> bool:
        """Nothing worked so far. The error alone does not say that: a VRF
        that could not be used is written there too, and the session runs."""
        c = sess.get("counters") or {}
        config = sess.get("config") or {}
        if c.get("conns_established"):
            if (sess.get("role") != "client" or not config.get("tls")
                    or c.get("bytes_tx") or c.get("bytes_rx")):
                return False
            # A client counts a connection before its TLS handshake. Nothing
            # worked if all have failed but those that can be open now.
            open_now = (max(1, int(config.get("concurrency") or 1))
                        if sess.get("running") else 0)
            return bool(c.get("conns_failed")) and (
                int(c.get("conns_attempted") or c["conns_established"])
                - int(c["conns_failed"]) <= open_now)
        err = str(c.get("last_error") or "")
        return bool(c.get("conns_failed")) or (
            not sess.get("running") and bool(err)
            and not err.startswith("vrf="))

    def _sid_at(self, row: int) -> str:
        item = self._table.item(row, self.COL_STATUS)
        return str(item.data(Qt.UserRole) or "") if item is not None else ""

    def _selected_sids(self) -> set:
        return {self._sid_at(i.row()) for i in
                self._table.selectionModel().selectedRows()} - {""}

    def _render_sessions(self, sessions: List[Dict[str, Any]]):
        mono = _mono_font()

        was_sorting = self._table.isSortingEnabled()
        # v0.2.94: snapshot the operator's chosen sort column + order
        # so the 3 s auto-refresh rebuild can put rows back in the same
        # order. Without this, clicking "sort by Uptime" lasts <3 s
        # before the next poll wipes the indicator. Same pattern the
        # Devices tab adopted in v0.2.92.
        sort_state = capture_sort_state(self._table)
        chosen = self._selected_sids()
        self._table.setSortingEnabled(False)
        self._table.setRowCount(len(sessions))
        for row, sess in enumerate(sessions):
            counters = sess.get("counters", {}) or {}
            session_id = str(sess.get("session_id", ""))
            role = (sess.get("role") or "").lower()
            cfg = sess.get("config") or {}
            proto = (sess.get("protocol") or cfg.get("protocol") or "raw").lower()
            running = bool(sess.get("running"))

            def _set(col, text, *, color: Optional[QColor] = None,
                     align=None, font: Optional[QFont] = None,
                     tooltip: Optional[str] = None, sid: bool = False):
                item = QTableWidgetItem(str(text))
                if color is not None:
                    item.setForeground(color)
                if align is not None:
                    item.setTextAlignment(align | Qt.AlignVCenter)
                if font is not None:
                    item.setFont(font)
                if tooltip is not None:
                    item.setToolTip(tooltip)
                if sid:
                    item.setData(Qt.UserRole, session_id)
                self._table.setItem(row, col, item)

            # Status pill — coloured dot + word. Tooltip on this cell
            # carries the FULL counter dump (see _build_status_tooltip).
            failing = self._is_failing(sess)
            _set(self.COL_STATUS,
                 ("● Failing" if running else "● Failed") if failing else
                 ("● Running" if running else "● Stopped"),
                 color=QColor("#dc2626" if failing else
                              "#16a34a" if running else "#94a3b8"),
                 align=Qt.AlignCenter, sid=True,
                 tooltip=self._build_status_tooltip(sess))

            # Role badge — client = blue, server = violet.
            _set(self.COL_ROLE, role.upper() if role else "—",
                 color=QColor(self._ROLE_COLORS.get(role, "#334155")),
                 align=Qt.AlignCenter, font=_bold_font())

            # Protocol badge — TLS marker glued on so the operator can
            # tell at a glance if encryption is wrapping the protocol.
            tls = bool(cfg.get("tls"))
            proto_text = (proto + "+tls").upper() if tls else proto.upper()
            _set(self.COL_PROTO, proto_text,
                 color=QColor(self._PROTO_COLORS.get(proto, "#334155")),
                 align=Qt.AlignCenter, font=_bold_font())

            target = self._build_target_label(sess)
            target_tip = (
                f"vrf={cfg.get('vrf') or '—'}  "
                f"src_ip={cfg.get('src_ip') or '—'}"
                if role == "client"
                else f"vrf={cfg.get('vrf') or '—'}  mode={cfg.get('mode') or '—'}"
            )
            _set(self.COL_TARGET, target, tooltip=f"{target}\n{target_tip}")

            _set(self.COL_CONNS,
                 self._fmt_count(counters.get("conns_established", 0)),
                 align=Qt.AlignRight)

            # Exact bytes go into the tooltip so the formatted column
            # stays glanceable but the operator can still pull raw
            # numbers without going to the API.
            tx = counters.get("bytes_tx", 0)
            rx = counters.get("bytes_rx", 0)
            _set(self.COL_TX, self._fmt_bytes(tx),
                 align=Qt.AlignRight, tooltip=f"{int(tx):,} bytes")
            _set(self.COL_RX, self._fmt_bytes(rx),
                 align=Qt.AlignRight, tooltip=f"{int(rx):,} bytes")

            _set(self.COL_RTT, self._fmt_rtt_ms(counters),
                 align=Qt.AlignRight)

            _set(self.COL_UPTIME,
                 self._fmt_uptime(counters.get("uptime_s", 0)),
                 align=Qt.AlignRight)

            short_sid = (session_id[:10] + "…") if len(session_id) > 11 else session_id
            _set(self.COL_SID, short_sid, font=mono,
                 color=QColor("#64748b"), tooltip=session_id)

            err = str(counters.get("last_error") or "")
            # "ConnectionRefusedError: [Errno 111] Connection refused": the
            # words come first, the rest is in the tooltip.
            _set(self.COL_ERR,
                 re.sub(r"^\w*[Ee]rror: (\[Errno -?\d+\] )?(?=.)", "", err),
                 color=QColor("#dc2626"), tooltip=err)

            if running:
                btn = QPushButton("Stop")
                btn.setCursor(Qt.PointingHandCursor)
                btn.setStyleSheet(
                    "QPushButton { background-color: #ffffff; "
                    "color: #b91c1c; border: 1px solid #fca5a5; "
                    "padding: 1px 8px; border-radius: 4px; "
                    "font-size: 10px; } "
                    "QPushButton:hover { background-color: #fef2f2; } "
                    "QPushButton:disabled { color: #cbd5e1; "
                    "border-color: #e5e7eb; }"
                )
                # Default-arg lambda captures THIS row's sid (closure-
                # in-loop trap otherwise).
                btn.clicked.connect(
                    (lambda _checked=False, _sid=session_id:
                     self._stop_session_by_id(_sid))
                )
                btn.setEnabled(session_id not in self._stopping)
                self._table.setCellWidget(row, self.COL_ACTION, btn)
            else:
                # Explicitly evict any prior-render Stop QPushButton at
                # this cell — setItem alone does NOT clear a cellWidget,
                # so a row that flipped running→stopped between polls
                # would otherwise keep its now-stale Stop button live,
                # POSTing /stop for a dead SID on click. Bug surfaced
                # in v0.2.88 code-review finding #2.
                self._table.removeCellWidget(row, self.COL_ACTION)
                self._table.setItem(row, self.COL_ACTION, QTableWidgetItem(""))

        self._table.setSortingEnabled(was_sorting)
        # Re-apply the captured sort indicator AFTER the rebuild.
        # No-op when the operator hasn't sorted yet (column == -1).
        restore_sort_state(self._table, sort_state)
        if self._selected_sids() != chosen:
            # Rows moved: select the same sessions, not the same places.
            self._table.clearSelection()
            model = self._table.selectionModel()
            for row in range(self._table.rowCount()):
                if self._sid_at(row) in chosen:
                    model.select(self._table.model().index(row, 0),
                                 model.Select | model.Rows)
        self._show_errors(any(
            (s.get("counters") or {}).get("last_error") for s in sessions))
        self._apply_session_filter()
        # Explicit overlay refresh — setRowCount fires model signals
        # the overlay already listens to, but a programmatic call is
        # cheap and pins the placeholder visibility even if a future
        # refactor breaks the signal path.
        try:
            self._empty_overlay.refresh()
        except Exception:
            pass

    def _show_errors(self, on: bool) -> None:
        """The error column takes the spare width while it is shown, else
        the last column does."""
        self._table.setColumnHidden(self.COL_ERR, not on)
        self._table.horizontalHeader().setStretchLastSection(not on)
        if on:
            self._table.setColumnWidth(self.COL_ACTION, 60)

    def _apply_session_filter(self, *_args) -> None:
        needle = ""
        try:
            needle = self._filter_edit.text().strip().lower()
        except Exception:
            return
        for row in range(self._table.rowCount()):
            if not needle:
                self._table.setRowHidden(row, False)
                continue
            hay: List[str] = []
            for col in (self.COL_ROLE, self.COL_PROTO,
                        self.COL_TARGET, self.COL_SID):
                item = self._table.item(row, col)
                if item is not None:
                    hay.append(item.text().lower())
                    ud = item.data(Qt.UserRole)
                    if isinstance(ud, str):
                        hay.append(ud.lower())
            self._table.setRowHidden(row, not any(needle in h for h in hay))
        self._empty_overlay.refresh()

    # ----- stop paths --------------------------------------------------

    def _spawn_stop_post(self, body: Dict[str, Any], url: Optional[str], *,
                         timeout_s: float = 8.0,
                         tag: str = "stop") -> None:
        """Async POST to /api/stateful_tcp/stop on the server of the rows.
        The next refresh poll catches up the table; `done` is for a stop
        that failed. The GUI thread never blocks on slow servers — bug
        surfaced in v0.2.88 code-review finding #4."""
        if not url:
            return
        worker = _JsonPostWorker(
            f"{url.rstrip('/')}/api/stateful_tcp/stop",
            json_body=body, timeout_s=timeout_s,
        )
        try:
            from utils.qthread_keepalive import keep
            keep(worker)
        except Exception:
            pass
        worker.done.connect(
            (lambda code, msg, _t=tag, _sid=body.get("session_id", ""):
             self._on_stop_post_done(code, msg, _t, _sid))
        )
        worker.start()

    def _on_stop_post_done(self, http_code: int, err: str, tag: str,
                           session_id: str = "") -> None:
        self._stopping.discard(session_id)
        if err:
            logger.debug(f"[STATEFUL TCP] {tag} POST failed: {err}")
            self._update_stop_buttons()     # it can be tried again
            QMessageBox.warning(self, "Stop failed", self._stop_problem(
                http_code, err, "the session was" if session_id
                else "the sessions were"))
        # Schedule a refresh so the row flips from running→stopped
        # without waiting for the next 3 s poll.
        QTimer.singleShot(150, self.refresh)

    @staticmethod
    def _stop_problem(http_code: int, err: str,
                      what: str = "the session was") -> str:
        if not http_code:
            return ("The server did not answer. It is not known whether "
                    f"{what} stopped.")
        if http_code in (401, 403):
            return ("This login may not stop sessions; it needs the operator "
                    f"or admin role (HTTP {http_code}).")
        return err

    def _stop_session_by_id(self, session_id: str) -> None:
        url = self._rows_url()
        if not session_id or not url or session_id in self._stopping:
            return
        self._stopping.add(session_id)
        self._update_stop_buttons()
        self._spawn_stop_post(
            {"session_id": session_id}, url,
            tag=f"per-row stop {session_id[:8]}",
        )

    def _update_stop_buttons(self) -> None:
        """A second click on Stop has to wait for the answer to the first."""
        for row in range(self._table.rowCount()):
            button = self._table.cellWidget(row, self.COL_ACTION)
            if button is not None:
                button.setEnabled(self._sid_at(row) not in self._stopping)

    def _on_stop_selected(self):
        url = self._rows_url()
        if not url:
            return
        # Filter out rows hidden by _apply_session_filter — a row
        # selected before the operator typed into the filter box stays
        # in selectionModel(), so a naive walk would stop sessions the
        # operator can no longer see. Bug surfaced in v0.2.88 code-
        # review finding #5.
        rows = sorted({
            i.row() for i in self._table.selectionModel().selectedIndexes()
            if not self._table.isRowHidden(i.row())
        })
        if not rows:
            QMessageBox.information(
                self, "Stop selected",
                "Select one or more visible session rows first."
            )
            return
        sids: List[str] = []
        for row in rows:
            it = self._table.item(row, self.COL_STATUS)
            if it is None:
                continue
            sid = it.data(Qt.UserRole)
            if sid:
                sids.append(str(sid))
        if not sids:
            return

        # v0.2.94: collect per-SID outcomes across the async fan-out
        # and surface them in MultiDeviceResultsDialog (✅/❌ prefixes)
        # so the operator sees exactly which sessions stopped instead
        # of just waiting for the next 3 s poll to (maybe) confirm.
        # Matches the v0.2.93 per-protocol apply-result consistency.
        self._spawn_bulk_stop(sids, dialog_title="Stop selected — results")

    def _spawn_bulk_stop(self, sids: List[str], *,
                         dialog_title: str = "Bulk stop — results") -> None:
        """Fan out one stop POST per SID, accumulate per-row results,
        show a MultiDeviceResultsDialog when all complete.

        Single-SID case still uses the dialog — the operator who
        selected one row asked for explicit confirmation, and an empty
        per-row dialog is friendlier than a silent fire-and-forget.
        """
        url = self._rows_url()
        if not url:
            return
        expected = len(sids)
        if expected == 0:
            return
        collected: List[str] = []
        # Short display labels for the dialog rows — full SID is in the
        # tooltip on each cell of the original table.
        def _short(sid: str) -> str:
            return (sid[:10] + "…") if len(sid) > 11 else sid

        def _on_one_done(http_code: int, err: str, sid: str) -> None:
            label = _short(sid)
            if err:
                collected.append(
                    f"❌ {label}: {self._stop_problem(http_code, err)}")
            else:
                collected.append(f"✅ {label}: stopped (HTTP {http_code})")
            # Trigger a refresh per-completion — same cadence as
            # _spawn_stop_post.  Cheap; the timer coalesces.
            QTimer.singleShot(150, self.refresh)
            if len(collected) >= expected:
                self._show_bulk_stop_results(
                    collected, expected, title=dialog_title,
                )

        for sid in sids:
            worker = _JsonPostWorker(
                f"{url.rstrip('/')}/api/stateful_tcp/stop",
                json_body={"session_id": sid}, timeout_s=8.0,
            )
            try:
                from utils.qthread_keepalive import keep
                keep(worker)
            except Exception:
                pass
            worker.done.connect(
                (lambda code, msg, _sid=sid: _on_one_done(code, msg, _sid))
            )
            worker.start()

    def _show_bulk_stop_results(self, results: List[str], expected: int,
                                *, title: str) -> None:
        ok = sum(1 for r in results if r.startswith("✅"))
        failed = expected - ok
        plural = "s" if expected != 1 else ""
        summary = f"Stopped {ok} of {expected} session{plural}"
        if failed:
            summary += f" — {failed} failed"
        try:
            from widgets.devices_tab import MultiDeviceResultsDialog
            dlg = MultiDeviceResultsDialog(title, summary, results, self)
            dlg.exec_()
        except Exception as exc:
            # Defensive fallback — the operator still gets a digest
            # even if the rich dialog can't construct (matches the
            # VXLAN apply fallback shipped in v0.2.93).
            logger.debug(
                f"[STATEFUL TCP] could not show results dialog: {exc}"
            )
            QMessageBox.information(
                self, title, f"{summary}\n\n" + "\n".join(results)
            )

    def _on_stop_all(self):
        url = self._rows_url()
        if not url:
            return
        confirm = QMessageBox.question(
            self, "Stop all stateful-TCP sessions",
            "Stop every running stateful-TCP session on "
            f"{server_name(self._parent_window, url)}?\n"
            "This affects every operator currently using the feature.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return
        # Empty body → server fans out stop_all_sessions(), one after the
        # other and up to 5 s each; the worker carries it without
        # blocking the GUI.
        self._spawn_stop_post({}, url, timeout_s=60.0, tag="stop-all")

    # ----- start path --------------------------------------------------

    def _on_start_clicked(self):
        url = self._get_server_url()
        if (getattr(self, "_unsupported", False)
                and url in (self._shown_url, "", None)):
            QMessageBox.information(
                self, "Stateful TCP unavailable",
                self._unsupported_reason or
                "The server doesn't expose /api/stateful_tcp/* — upgrade "
                "netgen-server to a build that includes the blueprint."
            )
            return

        if not url:
            QMessageBox.warning(self, "No server",
                                no_server_text(self._parent_window))
            return

        self._ask_and_start(_StatefulTcpConfigDialog(
            self, server=server_name(self._parent_window, url)), url)

    def _ask_and_start(self, dlg: _StatefulTcpConfigDialog, url: str) -> None:
        """Show the dialog and send what it says. After a refusal the same
        dialog comes back, with everything that was typed."""
        if dlg.exec_() != QDialog.Accepted:
            return
        payload = dlg.accepted_payload()
        if not payload:
            return
        worker = _JsonStartWorker(
            f"{url}/api/stateful_tcp/start",
            json_body=payload["body"], timeout_s=15.0,
        )
        try:
            from utils.qthread_keepalive import keep
            keep(worker)
        except Exception:
            pass
        worker.finished_ok.connect(lambda *_: self._on_start_ok())
        worker.failed.connect(
            lambda msg, code: self._on_start_failed(msg, code, dlg, url))
        # A second click would start it twice. The button keeps its width,
        # or "Stop selected" would move under the mouse.
        self._start_btn.setMinimumWidth(self._start_btn.width())
        self._start_btn.setEnabled(False)
        self._start_btn.setText("Starting…")
        worker.start()

    def _start_answered(self) -> None:
        self._start_btn.setEnabled(True)
        self._start_btn.setText("Start session…")

    def _on_start_ok(self) -> None:
        self._start_answered()
        QTimer.singleShot(150, self.refresh)

    def _on_start_failed(self, msg: str, http_code: int,
                         dlg: _StatefulTcpConfigDialog, url: str) -> None:
        self._start_answered()
        if http_code == 404:
            full = (
                "The server doesn't expose /api/stateful_tcp/* — upgrade "
                "netgen-server to a build that includes the blueprint."
            )
            if url == self._rows_url():
                self._enter_unsupported_mode(full)
            QMessageBox.information(self, "Stateful TCP unavailable", full)
            return
        if http_code in (401, 403):
            QMessageBox.warning(
                self, "Authentication failed",
                f"Server returned {http_code}. Set "
                f"NETGEN_AUTH_TOKEN with operator-or-admin role and "
                f"restart the client."
            )
            return
        if ask_again(self, start_problem(msg, http_code)):
            self._ask_and_start(dlg, url)

    # ------------------------------------------------------------------
    def cleanup_threads(self):
        """Stop the poll timer + drain the fetch worker on app close."""
        try:
            self._timer.stop()
        except Exception:
            pass
        try:
            if self._fetch_worker is not None:
                if self._fetch_worker.isRunning():
                    self._fetch_worker.wait(1000)
        except RuntimeError:
            pass
