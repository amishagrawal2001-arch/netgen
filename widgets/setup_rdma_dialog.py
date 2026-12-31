"""v0.5.27 — Setup RDMA wizard.

Companion to MakeDpdkReadyDialog. Drives install_rdma.sh on the
target server via /api/admin/install_rdma + /log polling. Much
simpler than the DPDK wizard:

  - install_rdma is a ~1-2 minute apt-install + kmod-load run
  - No IOMMU reboot prompt (RDMA stack doesn't touch BIOS settings)
  - No NIC bind step (RDMA uses kernel ib_uverbs, not VFIO)
  - No multi-phase plan; just spawn → tail → done

The dialog stays open after install completes so the operator can
see the final ibv_devices output (which lists detected RDMA HCAs).
"""
from __future__ import annotations

import json
import time
from urllib.parse import urlparse

from PyQt5.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QFont, QTextCursor
from PyQt5.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QMessageBox, QProgressBar, QPushButton,
    QTextEdit, QVBoxLayout,
)

from traffic_client.dpdk_menu_actions import _DpdkApiWorker, short_error
from utils.dpdk_orchestrator import (
    install_checks, install_error, install_reason,
)
from utils.server_errors import body_reason, response_reason
from widgets.dpdk_cards import checks_html
from widgets.tool_install_dialog import CancelButton


class _InstallRdmaWorker(QThread):
    """POSTs /api/admin/install_rdma, then signals 'kicked off'."""

    started_ok = pyqtSignal(dict)        # success body
    failed = pyqtSignal(str)             # error string

    def __init__(self, server_url: str):
        super().__init__()
        self.server_url = server_url.rstrip("/")

    def run(self) -> None:
        try:
            import requests
        except Exception as e:
            self.failed.emit(f"requests import failed: {e}")
            return
        try:
            r = requests.post(
                f"{self.server_url}/api/admin/install_rdma",
                timeout=15,
            )
        except Exception as e:
            self.failed.emit(f"POST failed: {e}")
            return
        if r.status_code == 409:
            try:
                body = r.json()
            except Exception:
                body = {}
            # Every server names "log_path" only for a running RDMA install.
            # Another install (DPDK, an upgrade) has to end first, and there
            # is nothing to follow here.
            if not body.get("log_path"):
                self.failed.emit(body_reason(body, r.status_code))
                return
            # Already running — that's fine, we'll just start polling.
            self.started_ok.emit({"started": False, "already_running": True,
                                  "log_path": body.get("log_path")})
            return
        if r.status_code != 200:
            self.failed.emit(response_reason(r))
            return
        try:
            self.started_ok.emit(r.json())
        except Exception as e:
            self.failed.emit(f"unparseable response: {e}")


class SetupRdmaDialog(QDialog):
    """Wizard for installing the RDMA stack on a netgen server."""

    def __init__(self, server_url: str, parent=None):
        super().__init__(parent)
        self.server_url = server_url.rstrip("/")
        self.setWindowTitle(f"Setup RDMA — {self._short_host()}")
        self.resize(820, 560)

        self._worker = None
        self._log_worker = None     # the request for the log that runs
        self._log_errors = 0        # how many in a row brought no log
        self._following = ""        # the status line while the install runs
        self._poll_timer = None
        self._install_finished = False
        self._again = False         # the button checks again
        self._check_worker = None
        self._checked = False       # the first look starts with the window

        v = QVBoxLayout(self)

        intro = QLabel(
            "<b>Setup RDMA</b> on <b>" + self._short_host() + "</b>"
            "<ul>"
            "<li><b>For RDMA tests:</b> <code>rdma-core</code>, "
            "<code>ibverbs-utils</code>, <code>perftest</code> (ib_send_bw, "
            "ib_read_bw, ib_write_bw)</li>"
            "<li><b>For DPDK with NVIDIA/Mellanox cards:</b> "
            "<code>libibverbs-dev</code>, <code>librdmacm-dev</code> (from "
            "old package sources also <code>libmlx5-dev</code>, "
            "<code>libmlx4-dev</code>)</li>"
            "<li><b>Extras:</b> <code>rdmacm-utils</code> (rping), "
            "<code>numactl</code>, <code>infiniband-diags</code>, "
            "<code>python3-pyverbs</code>, <code>mstflint</code>, "
            "<code>opensm</code> (stays turned off; one that is there already "
            "stays as it is), <code>libibmad-dev</code>, "
            "<code>libibumad-dev</code>, <code>libibnetdisc-dev</code></li>"
            "<li><b>Kernel modules</b>, also after a reboot: "
            "<code>ib_uverbs</code>, <code>rdma_cm</code>, "
            "<code>rdma_ucm</code>, <code>ib_umad</code>, "
            "<code>iw_cm</code></li>"
            "</ul>"
            "Other software of the server is not replaced or removed. This "
            "takes 1 to 3 minutes. The server is checked first."
        )
        intro.setWordWrap(True)
        intro.setTextFormat(Qt.RichText)
        v.addWidget(intro)

        self.progress = QProgressBar()
        self.progress.setRange(0, 0)  # indeterminate; install is short
        self.progress.setVisible(False)
        v.addWidget(self.progress)

        self.status_label = QLabel("Ready to install.")
        self.status_label.setWordWrap(True)
        v.addWidget(self.status_label)

        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setFont(QFont("Menlo, Consolas, monospace", 10))
        self.log_view.setLineWrapMode(QTextEdit.NoWrap)
        v.addWidget(self.log_view, stretch=1)

        btns = QHBoxLayout()
        self.cancel_btn = CancelButton("the RDMA tools", lambda: (self.server_url, "rdma", self._short_host()),
                                       self._poll_log)
        self.cancel_btn.says.connect(self._on_cancel_says)
        btns.addWidget(self.cancel_btn)
        btns.addStretch(1)
        self.install_btn = QPushButton("Install")
        self.install_btn.setDefault(True)
        self.install_btn.clicked.connect(self._on_install_clicked)
        btns.addWidget(self.install_btn)
        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self.reject)
        btns.addWidget(self.close_btn)
        v.addLayout(btns)

    def _short_host(self) -> str:
        try:
            p = urlparse(self.server_url)
            return p.hostname or self.server_url
        except Exception:
            return self.server_url

    def showEvent(self, ev) -> None:
        super().showEvent(ev)
        if not self._checked:
            self._check()

    def _check(self) -> None:
        """Ask the server whether the tools can be installed there. Nothing
        starts before the user has seen the answer."""
        self._checked = True
        self._again = False
        self.install_btn.setEnabled(False)
        self.status_label.setText(
            "Checking the server: internet, packages, disk space, cards…")
        self._check_worker = _DpdkApiWorker(
            "GET", f"{self.server_url}/api/admin/install_checks/rdma?fresh=1",
            timeout=120)
        self._check_worker.done.connect(self._on_checks)
        self._check_worker.start()

    def _on_checks(self, data, err) -> None:
        self._check_worker = None
        found = install_checks(data, err)
        self.install_btn.setEnabled(True)
        if found is None:       # an older server, its installer finds out
            self.status_label.setText("Ready to install.")
            return
        self.log_view.setLineWrapMode(QTextEdit.WidgetWidth)
        self.log_view.setHtml(checks_html(found, self))
        self._again = not found.get("can_start")
        self.install_btn.setText("Check again" if self._again else "Install")
        self.status_label.setText(
            "Fix this on the server, then check again." if self._again else
            "Ready to install.")

    def _on_install_clicked(self) -> None:
        if self._worker and self._worker.isRunning():
            return
        if self._again:
            self._check()
            return
        self.install_btn.setEnabled(False)
        self.progress.setVisible(True)
        self.status_label.setText("POSTing /api/admin/install_rdma...")
        self.log_view.clear()
        self.log_view.setLineWrapMode(QTextEdit.NoWrap)

        # Never a child of the window: closing it would destroy a thread that
        # still runs, and Qt ends the client for that.
        self._worker = _InstallRdmaWorker(self.server_url)
        self._worker.started_ok.connect(self._on_install_started)
        # Through a function, which keeps the window: a refusal is told also
        # when it is closed by then.
        self._worker.failed.connect(lambda err: self._on_install_failed(err))
        self._worker.start()

    def _on_install_started(self, body: dict) -> None:
        self._worker = None
        already = body.get("already_running")
        log_path = body.get("log_path", "")
        if already:
            self._following = (
                f"RDMA install already running on server. Tailing existing log {log_path}..."
            )
        else:
            self._following = (
                f"install_rdma.sh started (pid {body.get('pid')}). Tailing log..."
            )
        self.status_label.setText(self._following)
        self._log_errors = 0
        self.cancel_btn.begin()
        # Start polling /api/admin/install_rdma/log every 2 s.
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(2000)
        self._poll_timer.timeout.connect(self._poll_log)
        self._poll_timer.start()
        self._poll_log()

    def _on_install_failed(self, err: str) -> None:
        self._worker = None
        self.progress.setVisible(False)
        self.install_btn.setEnabled(True)
        self.status_label.setText(f"Install failed to start: {err}")
        QMessageBox.warning(self if self.isVisible() else self.parent(),
                            "Setup RDMA", f"Failed to start install:\n\n{err}")

    def _on_cancel_says(self, text: str, kind: str) -> None:
        if kind == "warn":
            self._following = text
        self.status_label.setText(text)

    def _poll_log(self) -> None:
        """Ask for the log in a thread, one request at a time."""
        if self._log_worker is not None:
            return
        self._log_worker = _DpdkApiWorker(
            "GET", f"{self.server_url}/api/admin/install_rdma/log", timeout=8)
        self._log_worker.done.connect(self._on_log)
        self._log_worker.start()

    def _on_log(self, body, err) -> None:
        self._log_worker = None
        error = short_error(err)
        if not error and install_error(body):
            error = body_reason(body, body["_status_code"])
        if error or "running" not in body:
            # The server may only be busy. Ask again at the next tick.
            self._log_errors += 1
            if self._log_errors >= 3:
                self.status_label.setText(
                    f"No log from {self._short_host()}: "
                    f"{(error or 'the answer is no log').rstrip('.')}. The "
                    f"install may still be running there. Asking again...")
            return
        self.status_label.setText(self.cancel_btn.look(body) or self._following)
        self._log_errors = 0

        log_text = body.get("log", "")
        # Re-render the whole log each tick — it's small (<10 KB
        # typical). Preserves scroll position only when the user
        # has manually scrolled up.
        if log_text and log_text != self.log_view.toPlainText():
            scrollbar = self.log_view.verticalScrollBar()
            at_bottom = scrollbar.value() >= scrollbar.maximum() - 4
            self.log_view.setPlainText(log_text)
            if at_bottom:
                self.log_view.moveCursor(QTextCursor.End)

        if not body.get("running", False):
            self._install_finished = True
            if self._poll_timer:
                self._poll_timer.stop()
            self.progress.setVisible(False)
            self.cancel_btn.over()
            rc = body.get("return_code")
            reason = install_reason(log_text, "RDMA")
            if body.get("cancelled"):
                self.status_label.setText(
                    "Cancelled. The packages that were already installed stay. "
                    "Install goes on from there.")
                self.install_btn.setEnabled(True)
            elif rc == 0:
                self.status_label.setText(
                    f"✓ RDMA install complete. {reason}" if reason else
                    "✓ RDMA install complete. Review the ibv_devices output above."
                )
                self.install_btn.setText("Re-install")
                self.install_btn.setEnabled(True)
            else:
                self.status_label.setText(
                    f"✗ RDMA is not ready. {reason}" if reason else
                    f"✗ install_rdma.sh exited rc={rc}. See log above for the failing step."
                )
                self.install_btn.setEnabled(True)

    def done(self, result) -> None:
        """Closed. The install goes on on the server, only the log is not
        followed any more. The threads end by themselves."""
        if self._poll_timer:
            self._poll_timer.stop()
        for signal in (self._worker and self._worker.started_ok,
                       self._log_worker and self._log_worker.done,
                       self._check_worker and self._check_worker.done):
            try:
                if signal:
                    signal.disconnect()
            except TypeError:
                pass            # nothing connected any more
        super().done(result)
