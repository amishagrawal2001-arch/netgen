"""'Make DPDK Ready' dialog — v0.3.11.

Replaces the manual 9-click chain (Tools→DPDK→Status, then IOMMU,
then VFIO, then hugepages, then bind…) with a single dialog that:

  1. Polls ``GET /api/dpdk/status`` to see what's missing.
  2. Computes the action plan via ``utils.dpdk_orchestrator.plan``.
  3. Walks each action sequentially, showing live progress.
  4. Pauses on actions that require a reboot (IOMMU) and prompts.
  5. For the bind step, pops a NIC picker and runs the bind.
  6. Re-polls status after each action to verify it succeeded.

Built on top of the existing ``_DpdkApiWorker`` HTTP plumbing in
``traffic_client.dpdk_menu_actions`` — no new endpoints, no new
threading model. The wizard (Phase 3) and Blast-a-Flow (Phase 4)
both reuse this dialog as a sub-step.
"""

from __future__ import annotations

import html
import json as _json
import logging
import re
from typing import List, Optional

from PyQt5.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QFont
from PyQt5.QtWidgets import (
    QApplication, QComboBox, QDialog, QDialogButtonBox, QGroupBox, QHBoxLayout,
    QLabel, QListWidget, QListWidgetItem, QMessageBox, QPushButton,
    QRadioButton, QSizePolicy, QSpinBox, QTextBrowser, QVBoxLayout,
    QWidget,
)

from utils.dpdk_orchestrator import (
    INSTALL_NEEDS_REBOOT, ONLY_VFIO_CARDS, Action, ActionKind, answer_error,
    augment_with_bind_history, card_hint, card_needs_vfio,
    classify_iface_driver, has_dpdk_driver, install_error,
    install_runs_already, is_dpdk_ready, is_management_card, link_text,
    missing_for_vfio_cards, missing_parts, part_state,
    hugepages_set, pick_default_bind_target, plan, reboot_note,
    recommended_hugepages, set_hugepages, status_error, why_not_usable,
)


logger = logging.getLogger(__name__)


def _fmt_mmss(seconds: int) -> str:
    """v0.5.19: format seconds as m:ss for the wizard ETA labels.
    Examples: 65 → '1:05', 600 → '10:00', 7 → '0:07'."""
    seconds = max(0, int(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


# Reuse the existing HTTP worker from dpdk_menu_actions — same auth
# header handling + timeout semantics + signal shape. Importing here
# keeps the dialog self-contained from the GUI mixin's POV.
def _api_worker():
    """Late-import so this module loads without pulling the whole
    menu_actions chain (avoids circular import in tests)."""
    from traffic_client.dpdk_menu_actions import _DpdkApiWorker
    return _DpdkApiWorker


# ─────────────────────────────────── status row widget

_OK = "✓"
_PENDING = "○"
_RUNNING = "◐"
_FAIL = "✗"
_SKIP = "—"


class _StepRow(QListWidgetItem):
    """One row in the action list. Tracks status icon + label.

    Pure data — the parent QListWidget paints it. We pre-format the
    text so future tweaks don't need a custom item delegate.
    """

    def __init__(self, action: Action):
        super().__init__()
        self._action = action
        self._state = "pending"
        self._render()

    def set_state(self, state: str, note: str = "") -> None:
        """state ∈ {pending, running, ok, fail, skip}."""
        self._state = state
        self._note = note
        self._render()

    def _render(self) -> None:
        icon = {
            "pending": _PENDING, "running": _RUNNING, "ok": _OK,
            "fail":    _FAIL,    "skip":    _SKIP,
        }.get(self._state, _PENDING)
        label = self._action.label
        note = getattr(self, "_note", "")
        # v0.5.18: append ETA to pending/running rows so operators
        # see "5-10 min" before clicking Run, not 8 minutes in.
        # Once the step completes (ok/fail/skip) the ETA becomes
        # irrelevant — drop it to keep the row clean.
        eta = getattr(self._action, "eta", "") or ""
        if eta and self._state in ("pending", "running"):
            label = f"{label}  [{eta}]"
        suffix = f"  — {note}" if note else ""
        self.setText(f"  {icon}  {label}{suffix}")
        # Colour the state — green ok, red fail, grey skip.
        from PyQt5.QtGui import QColor
        self.setForeground(QColor({
            "pending": "#475569",
            "running": "#1d4ed8",
            "ok":      "#166534",
            "fail":    "#b91c1c",
            "skip":    "#94a3b8",
        }.get(self._state, "#475569")))


# ─────────────────────────────────── the dialog


class MakeDpdkReadyDialog(QDialog):
    """Top-of-funnel orchestrator UI. Opens, surveys, executes,
    closes.

    Lifecycle:
      * __init__ → builds the dialog shell, kicks an initial
        ``GET /api/dpdk/status`` to discover state.
      * On status response: runs ``plan()``, populates the row list,
        flips the Run button enabled.
      * Run click → walks rows in order, one HTTP call per row.
      * Bind row → opens NIC picker; uses ``pick_default_bind_target``
        to preselect.
      * Reboot row (IOMMU) → after success, shows a "reboot now then
        click Make Ready again" message and closes.
      * Success → posts a status-bar toast + emits ``finished_ready``
        signal so callers (Quick Start wizard, Blast-a-Flow) can chain.
    """

    # Emitted on successful completion of the full plan. Payload:
    # name of the freshly-bound NIC (so Blast-a-Flow can target it).
    finished_ready = pyqtSignal(str)

    # What is left to do in this window when DPDK is ready already.
    READY_BUTTON = "Choose another card…"
    READY_NEXT = ""             # another sentence about that button

    def __init__(
        self,
        server_url: str,
        *,
        management_iface: Optional[str] = None,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Make DPDK Ready")
        self.setMinimumWidth(680)
        self.resize(720, 520)
        # v0.3.11: application-modal so the main window is blocked
        # while the orchestrator runs. User reported they could
        # click around the main GUI with Blast a Flow open — on
        # macOS, QDialog defaults to window-modal which doesn't
        # always block the parent cleanly. Explicit
        # ApplicationModal is the cross-platform safe choice.
        # Also inherited by DpdkBlastFlowDialog (subclass) so the
        # blast-flow dialog gets the same blocking behaviour.
        self.setWindowModality(Qt.ApplicationModal)
        self._server_url = server_url.rstrip("/")
        self._mgmt_iface = management_iface
        self._actions: List[Action] = []
        self._rows: List[_StepRow] = []
        self._bound_iface: Optional[str] = None
        # The last /api/dpdk/status answer, with the steps done since, and
        # the server's cards. None: not known.
        self._status: dict = {}
        self._cards: Optional[List[dict]] = None
        # The card the user picked, as this server listed it. Set before the
        # bind step only when that card needed more steps first.
        self._picked: Optional[dict] = None
        self._used_card: Optional[dict] = None
        self._workers: List[QThread] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(10)

        # Header explains intent so the operator doesn't have to
        # guess what "Make Ready" entails.
        hdr = QLabel(
            "<b>Make DPDK Ready</b><br/>"
            "<span style='color:#475569;'>Finds what is missing for "
            "DPDK on this server and runs each fix in turn: install, "
            "IOMMU and VFIO (with a reboot, not for NVIDIA/Mellanox "
            "cards), hugepages, choose a card.</span>"
        )
        hdr.setWordWrap(True)
        outer.addWidget(hdr)

        # Server label (so multi-server users know which one they're
        # remediating).
        srv = QLabel(
            f"<b>Server:</b> <code>{self._server_url}</code>"
        )
        srv.setStyleSheet("color: #334155;")
        outer.addWidget(srv)

        # v0.3.11: advanced-options group — hugepage size + count,
        # plus tx-cores override. Collapsed visually by sitting in a
        # single QGroupBox so newcomers can ignore it. Defaults are
        # always correct for 99% of cases.
        adv = QGroupBox("Advanced options (defaults are usually fine)")
        adv_layout = QVBoxLayout(adv)
        adv_layout.setSpacing(4)

        hp_row = QHBoxLayout()
        hp_lbl = QLabel("Hugepages:")
        hp_lbl.setToolTip(
            "Number of hugepages to reserve. Each DPDK port wants "
            "~256–512 MB of hugepage memory; the default count gives "
            "~2 GB which is enough for several 10 G NICs. Use 1 GB "
            "pages for very-high-throughput (>100 G aggregate)."
        )
        self._hugepages = QSpinBox()
        self._hugepages.setMinimum(2)
        self._hugepages.setMaximum(16384)
        self._hugepages.setValue(recommended_hugepages())
        self._hugepage_2mb = QRadioButton("2 MB pages")
        self._hugepage_2mb.setChecked(True)
        self._hugepage_1gb = QRadioButton("1 GB pages")
        # v0.3.11: the server's /api/dpdk/hugepages handler only
        # accepts "2MB" today — sending "1GB" returns a 400.
        # Disable the radio with an explanatory tooltip rather than
        # let the operator pick a broken option. Server-side 1 GB
        # support is a follow-up; the orchestrator/dialog plumbing
        # is already in place for when it lands.
        self._hugepage_1gb.setEnabled(False)
        self._hugepage_1gb.setToolTip(
            "Not yet supported by the server — /api/dpdk/hugepages "
            "only accepts 2 MB pages today. 1 GB support is on the "
            "roadmap. For now, allocate more 2 MB pages instead."
        )
        hp_row.addWidget(hp_lbl)
        hp_row.addWidget(self._hugepages)
        hp_row.addSpacing(8)
        hp_row.addWidget(self._hugepage_2mb)
        hp_row.addWidget(self._hugepage_1gb)
        self._hugepages_there = QLabel("")
        self._hugepages_there.hide()
        hp_row.addWidget(self._hugepages_there)
        hp_row.addStretch(1)
        adv_layout.addLayout(hp_row)
        # When operator flips to 1 GB, default count to something
        # sensible (2 GB total = 2 × 1 GB). Reverting goes back to
        # the 2 MB recommendation.
        self._hugepage_1gb.toggled.connect(self._on_hp_size_changed)
        self._hugepages.valueChanged.connect(self._use_hugepages)
        self._hugepage_1gb.toggled.connect(self._use_hugepages)

        cores_row = QHBoxLayout()
        cores_lbl = QLabel("TX cores (0 = auto):")
        cores_lbl.setToolTip(
            "Number of CPU cores tx_worker pins to. Auto-pick is "
            "usually right — DPDK uses NUMA + isolated-CPU hints to "
            "pick non-noisy cores. Override only if you've already "
            "isolated specific cores in /etc/default/grub."
        )
        self._tx_cores = QSpinBox()
        self._tx_cores.setMinimum(0)
        self._tx_cores.setMaximum(64)
        self._tx_cores.setValue(0)
        self._tx_cores.setSpecialValueText("auto")
        cores_row.addWidget(cores_lbl)
        cores_row.addWidget(self._tx_cores)
        cores_row.addStretch(1)
        adv_layout.addLayout(cores_row)

        outer.addWidget(adv)

        # Action list — populated after status fetch.
        self._list = QListWidget()
        self._list.setStyleSheet(
            "QListWidget { border: 1px solid #cbd5e1; "
            "border-radius: 4px; padding: 6px; font-family: "
            "Menlo, Monaco, monospace; font-size: 12px; }"
        )
        # v0.3.11 layout follow-up: after a successful bind the
        # action row text grows long (e.g. "✓ Bind a NIC to vfio-
        # pci — enp181s0f0np0 — bifurcated (no rebind needed)").
        # Without elide-mode the list forces the dialog wider,
        # which triggers a Sample Stream grid reflow downstream
        # in DpdkBlastFlowDialog where field overlaps reappear.
        # Elide + word-wrap keeps the dialog at a stable width
        # and overlong rows just truncate / wrap in place.
        self._list.setTextElideMode(Qt.ElideRight)
        self._list.setWordWrap(True)
        # Prevent horizontal scroll-bar from sneaking in when a
        # row's natural width exceeds the list — we WANT elide,
        # not scroll.
        self._list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarAlwaysOff,
        )
        outer.addWidget(self._list, 1)

        # Detail / log area for the most recent action.
        #
        # v0.5.32: switched from QLabel → QTextBrowser. The QLabel
        # had two operator-blocking UX bugs:
        #   1. No scroll. A v0.5.20 inline log tail (30 lines of
        #      meson errors, apt failures, etc.) overflowed the
        #      label's fixed render area — operators could see
        #      only the top ~10 lines.
        #   2. No text selection. QLabel doesn't allow text-select
        #      by default; even setTextInteractionFlags(
        #      Qt.TextSelectableByMouse) only enables click-drag —
        #      Ctrl+C / right-click-Copy still wouldn't work.
        #      Operators couldn't paste log content into a chat /
        #      bug report.
        # QTextBrowser solves both: built-in scrollbars,
        # text-selectable by default, Ctrl+C / right-click-Copy
        # work out of the box, and setText() still accepts the
        # rich HTML the existing setText calls send.
        self._detail = QTextBrowser()
        self._detail.setReadOnly(True)
        self._detail.setOpenExternalLinks(True)  # Any <a> in the log links open in browser
        self._detail.setText("Surveying server…")
        self._detail.setStyleSheet(
            "QTextBrowser { "
            "color: #475569; "
            "font-size: 11px; "
            "background: #f9fafb; "
            "border: 1px solid #e5e7eb; "
            "border-radius: 4px; "
            "padding: 6px 8px; "
            "}"
        )
        # Min height ensures ~12 lines visible without scroll;
        # max height lets the dialog stay reasonable on small
        # screens (operator scrolls within the viewer for the rest).
        self._detail.setMinimumHeight(180)
        self._detail.setMaximumHeight(360)
        self._detail.setSizePolicy(
            QSizePolicy.Expanding, QSizePolicy.Expanding,
        )
        outer.addWidget(self._detail, 1)

        # Buttons. Run starts disabled — enabled after status fetch
        # populates the action list.
        btns = QDialogButtonBox()
        self._run_btn = QPushButton("Run All Steps")
        self._run_btn.setEnabled(False)
        self._run_btn.setDefault(True)
        self._run_btn.clicked.connect(self._on_run)
        btns.addButton(self._run_btn, QDialogButtonBox.ActionRole)
        # v0.3.11 fix #6: "Unbind NIC..." button so the operator can
        # revert a bound NIC to kernel use without hunting through
        # Tools→DPDK→Unbind. Reuses the existing menu handler.
        self._unbind_btn = QPushButton("Unbind NIC…")
        self._unbind_btn.setToolTip(
            "Return a DPDK-bound NIC to the kernel network stack. "
            "Useful when re-purposing a NIC or troubleshooting a "
            "failed bind."
        )
        self._unbind_btn.clicked.connect(self._on_unbind_request)
        btns.addButton(self._unbind_btn, QDialogButtonBox.ActionRole)
        # v0.5.34: persistent "Reboot Server…" button.
        # Operator request after the v0.5.33 close-out: "allow user
        # to reboot the server from same window".
        # v0.5.15 added an inline reboot prompt that only appeared
        # AFTER an IOMMU step succeeded. That covered the canonical
        # path (Make DPDK Ready → IOMMU edit → reboot) but missed
        # the recovery cases:
        #   - operator manually edited /etc/default/grub and wants
        #     to reboot to test
        #   - operator ran Setup DPDK earlier without IOMMU prompt
        #     (because it was already set) but needs to reboot for
        #     a different reason (kernel module sticky-state etc.)
        #   - operator wants to verify the DPDK install survives
        #     a reboot
        # Surfacing the reboot here removes the friction of
        # alt-tabbing to a terminal for `sudo reboot`.
        self._reboot_btn = QPushButton("Reboot Server…")
        self._reboot_btn.setToolTip(
            "Reboot the target server via POST /api/system/reboot. "
            "Server replies first, then schedules the reboot ~3 s "
            "later so the HTTP response reaches you cleanly. "
            "Useful for picking up IOMMU / GRUB / sysctl changes "
            "that need a fresh boot."
        )
        self._reboot_btn.clicked.connect(self._on_reboot_request)
        btns.addButton(self._reboot_btn, QDialogButtonBox.ActionRole)
        # Return must not press them. It did when Run All Steps was off,
        # because the focus goes to the next button then.
        self._unbind_btn.setAutoDefault(False)
        self._reboot_btn.setAutoDefault(False)
        self._close_btn = QPushButton("Close")
        self._close_btn.clicked.connect(self.reject)
        btns.addButton(self._close_btn, QDialogButtonBox.RejectRole)
        outer.addWidget(btns)
        # The wrapped text at the top needs more than the default height; the
        # buttons covered the end of the detail pane. On a small screen the
        # list and the detail pane get lower.
        screen = self.screen() or QApplication.primaryScreen()
        room = screen.availableGeometry().height() - 40
        needed = max(self.height(), outer.totalHeightForWidth(self.width()))
        self.resize(self.width(), max(
            outer.minimumHeightForWidth(self.width()), min(needed, room)))

        # Defer the initial status fetch to showEvent — that way
        # constructing the dialog (e.g. in tests) doesn't spawn a
        # QThread that outlives the test object and segfaults on
        # interpreter teardown. The fetch happens immediately on
        # first show.
        self._initial_fetch_pending = True

    def showEvent(self, ev):
        super().showEvent(ev)
        if self._initial_fetch_pending:
            self._initial_fetch_pending = False
            self._fetch_status()

    # ─────────────────────────────── status fetch + plan

    def _fetch_status(self) -> None:
        Worker = _api_worker()
        w = Worker(
            method="GET",
            url=f"{self._server_url}/api/dpdk/status",
            timeout=10,
        )
        # Never a child of the dialog: closing it would destroy a thread
        # that still runs, and Qt ends the client for that.
        w.done.connect(self._on_status_ready)
        self._workers.append(w)
        w.start()

    def done(self, result) -> None:
        """Closed or cancelled: nothing more may run or open a window."""
        self._stop_install_dpdk_poll()
        for w in self._workers:
            if str(getattr(w, "url", "")).endswith("/api/system/reboot"):
                continue        # a refused reboot must still be told
            try:
                w.done.disconnect()
            except TypeError:
                pass            # nothing connected any more
        super().done(result)

    def _on_status_ready(self, data, err) -> None:
        error = status_error(data, err)
        if error:
            self._detail.setText(
                f"<span style='color:#b91c1c;'>Failed to fetch DPDK "
                f"status: {html.escape(error)}</span>"
            )
            return
        self._status = dict(data)
        # Which steps are needed depends on the cards, and the status answer
        # of many servers does not list them.
        Worker = _api_worker()
        w = Worker(
            method="GET",
            url=f"{self._server_url}/api/dpdk/interfaces",
            timeout=15,
        )
        w.done.connect(self._on_cards_ready)
        self._workers.append(w)
        w.start()

    def _on_cards_ready(self, data, err) -> None:
        error = answer_error(data, err)
        if error:
            logger.warning(f"[MAKE READY] cards not known: {error}")
            self._cards = self._status.get("interfaces") or None
        else:
            self._cards = data.get("interfaces") or []
        self._show_plan()

    def _show_plan(self) -> None:
        """Fill the list of steps from what is known about the server."""
        data = self._status
        # Cards that can't be listed need nothing here: the user can only
        # pick a card from that list, and picking one adds its steps.
        self._actions = plan(
            data,
            interfaces=self._cards or [],
            card=self._picked,
            management_iface=self._mgmt_iface,
        )
        self._step_idx = 0
        self._list.clear()
        self._rows = []
        for action in self._actions:
            row = _StepRow(action)
            self._list.addItem(row)
            self._rows.append(row)
        there = not self._use_hugepages()
        for box in (self._hugepages, self._hugepage_2mb, self._hugepage_1gb):
            box.setHidden(there)
        self._hugepages.setEnabled(True)
        self._hugepages_there.setText(hugepages_set(data))
        self._hugepages_there.setVisible(there)
        hint = " ".join(filter(None, (
            card_hint(data, self._cards, management_iface=self._mgmt_iface),
            reboot_note(data),
        )))
        hint = f"<br><br>{html.escape(hint)}" if hint else ""
        if is_dpdk_ready(data, self._cards or [], card=self._picked,
                         management_iface=self._mgmt_iface):
            # v0.5.39: build a positive summary of what's already in
            # place. Pre-fix the dialog showed "✓ DPDK is already
            # ready" + empty action list — operators were confused
            # ("what does ready mean? what's running?"). The
            # summary surfaces every component so the operator can
            # see at a glance the full state.
            rows_html = []
            for label, key in (
                ("DPDK installed (libdpdk)", "dpdk_installed"),
                ("tx_worker binary", "tx_worker_exists"),
                ("Hugepages allocated", "hugepages_configured"),
                ("Hugepages mounted (/mnt/huge)", "hugepages_mounted"),
                ("IOMMU enabled in kernel", "iommu_enabled"),
                ("vfio module loaded", "vfio_loaded"),
                ("vfio-pci module loaded", "vfio_pci_loaded"),
            ):
                if data.get(key) is None:
                    continue
                ok = part_state(data, key, self._cards,
                                management_iface=self._mgmt_iface)
                icon, color = {
                    True: ("✓", "#166534"), False: ("✗", "#b91c1c"),
                    None: ("—", "#64748b"),
                }[ok]
                note = f": off, {ONLY_VFIO_CARDS}" if ok is None else ""
                rows_html.append(
                    f"<li style='color:{color};'>{icon} {label}{note}</li>"
                )
            n_bound = sum(classify_iface_driver(c) == "bound"
                          for c in self._cards or [])
            if n_bound:
                rows_html.append(
                    f"<li style='color:#166534;'>NICs bound to "
                    f"vfio-pci: {n_bound}</li>"
                )
            dpdk_ver = html.escape(str(data.get("dpdk_version") or "?"))
            self._detail.setText(
                "<b style='color:#166534;'>✓ DPDK is already ready "
                "on this server.</b>"
                f"<br><br>DPDK version: <code>{dpdk_ver}</code>"
                "<br><br><b>Current state:</b>"
                f"<ul>{''.join(rows_html)}</ul>"
                + (self.READY_NEXT or
                   f"To use another card, click <b>{self.READY_BUTTON}</b>. "
                   f"Otherwise close this dialog.") + hint
            )
            # v0.5.39: keep the button ENABLED so the operator can still
            # trigger a re-bind. Pre-fix it was disabled entirely (label
            # "Nothing to do") — operator with a newly-added NIC had no
            # entry point.
            self._run_btn.setText(self.READY_BUTTON)
            self._run_btn.setEnabled(True)
            return
        self._detail.setText(
            f"Survey complete — {len(self._actions)} action(s) needed. "
            f"Click <b>Run All Steps</b> to proceed." + hint
        )
        self._run_btn.setText("Run All Steps")
        self._run_btn.setEnabled(bool(self._actions))

    # ─────────────────────────────── action execution

    def _on_run(self) -> None:
        self._run_btn.setEnabled(False)
        self._close_btn.setText("Cancel")
        # A second try goes on where the first one stopped: a refused bind
        # must not install DPDK again.
        self._step_idx = 0
        while (self._step_idx < len(self._rows)
               and self._rows[self._step_idx]._state == "ok"):
            self._step_idx += 1
        self._advance()

    def _step_failed(self, row: _StepRow, short: str, text: str) -> None:
        """Mark a step as failed and say why, in the server's words."""
        if row._action.kind == ActionKind.ALLOCATE_HUGEPAGES:
            self._hugepages.setEnabled(True)
            text += ("\nYou can change the number of hugepages above, then "
                     "click Retry.")
        row.set_state("fail", " ".join(short.split())[:120])
        text = html.escape(text.strip()).replace("\n", "<br>")
        self._detail.setText(f"<span style='color:#b91c1c;'>{text}</span>")
        self._run_btn.setText("Retry")
        self._run_btn.setEnabled(True)
        self._close_btn.setText("Close")

    def _step_ok(self, action: Action, row: _StepRow, note: str = "") -> None:
        """Mark a step as done, and remember what it changed."""
        row.set_state("ok", note)
        if not action.needs_reboot:
            self._status.update(dict.fromkeys(action.satisfies_keys, True))

    def _advance(self) -> None:
        if self._step_idx >= len(self._actions):
            self._on_all_done()
            return
        action = self._actions[self._step_idx]
        row = self._rows[self._step_idx]
        row.set_state("running")
        self._list.scrollToItem(row)
        self._detail.setText(f"Running: {action.label}…")

        if action.kind == ActionKind.BIND_INTERFACE:
            self._run_bind_step(action, row)
            return

        if action.kind == ActionKind.ALLOCATE_HUGEPAGES:
            self._hugepages.setEnabled(False)   # too late to change it
        # All other actions: just POST to the endpoint with the body.
        Worker = _api_worker()
        # IOMMU + install can take a long time; bump the timeout.
        timeout = 600 if action.kind == ActionKind.INSTALL_DPDK else 60
        w = Worker(
            method=action.method,
            url=f"{self._server_url}{action.endpoint}",
            json=action.body,
            timeout=timeout,
        )
        w.done.connect(
            lambda data, err, a=action, r=row: self._on_step_done(a, r, data, err)
        )
        self._workers.append(w)
        w.start()

    def _on_step_done(self, action: Action, row: _StepRow,
                      data, err) -> None:
        runs = (action.kind == ActionKind.INSTALL_DPDK
                and install_runs_already(data))     # then wait for that one
        error = "" if runs else answer_error(data, err)
        if error:
            self._step_failed(row, error, f"{action.label} failed: {error}")
            return

        # v0.5.17: INSTALL_DPDK is special. The HTTP 200 from
        # /api/admin/install_dpdk only confirms the script SPAWNED
        # — install_dpdk.sh runs for 5-10 minutes in the background.
        # Previously the wizard treated the immediate 200 as
        # completion and marched forward; operator hit "all steps ✓"
        # but the install was still running (or already failed
        # silently). Verify Installation then showed everything
        # missing.
        #
        # Now: keep the row in "running" state, start polling
        # /api/admin/install_dpdk/log until `running=False`. Then
        # check return_code to decide ✓ vs ✗.
        if action.kind == ActionKind.INSTALL_DPDK:
            # Don't set "ok" yet — script's still running. Show the
            # spawn-confirmation in the detail pane and start the
            # poll timer.
            log_path = (data or {}).get("log_path") or "(no log path)"
            self._detail.setText(
                f"<b>Installing DPDK runtime + building tx_worker</b>"
                f" — typically 5-10 minutes on a clean Ubuntu host.<br>"
                f"<span class='muted'>Log: <code>{log_path}</code></span>"
                f"<br>Polling for completion…"
            )
            self._start_install_dpdk_poll(action, row)
            return

        self._step_ok(action, row)
        if action.needs_reboot:
            # IOMMU success — reboot then come back.
            #
            # v0.5.15: prompt with an inline "Reboot Now" button. The
            # GRUB cmdline change doesn't take effect until reboot, so
            # making the operator alt-tab to a terminal and run
            # `sudo reboot` is friction. POST /api/system/reboot
            # (v0.5.2+) lets us trigger the reboot from the dialog.
            #
            # Three-button choice:
            #   Reboot Now        → POST /api/system/reboot, close dialog
            #   I'll Reboot Later → just close (user reboots manually)
            #   Cancel            → leave dialog open (user reviews log)
            self._detail.setText(
                "<b>Reboot required.</b> IOMMU has been written to the "
                "kernel cmdline. Reboot the server, then click "
                "<i>Make DPDK Ready</i> again to continue from where "
                "we left off."
            )
            self._prompt_reboot(action)
            self._close_btn.setText("Close")
            return

        self._step_idx += 1
        self._advance()

    def _prompt_reboot(self, action: Action) -> None:
        """v0.5.15: prompt operator about the IOMMU-required reboot
        and offer an inline 'Reboot Now' button that hits
        /api/system/reboot. Falls back to a friendly message if the
        server's too old to have the endpoint (pre-v0.5.2)."""
        # parsing the server's host out of the URL for the body
        host = self._server_url
        for prefix in ("http://", "https://"):
            if host.startswith(prefix):
                host = host[len(prefix):]
                break
        host = host.rstrip("/").split(":")[0]

        msg = QMessageBox(self)
        msg.setIcon(QMessageBox.Question)
        msg.setWindowTitle("Reboot Required")
        msg.setText(
            f"<b>IOMMU has been enabled on {host}.</b>"
        )
        msg.setInformativeText(
            "The kernel cmdline change doesn't take effect until the "
            "host reboots. After it comes back up, run <b>Make DPDK "
            "Ready</b> again — the wizard will skip the already-"
            "completed steps automatically.\n\n"
            "Reboot the server now?"
        )
        reboot_btn = msg.addButton(
            "Reboot Now", QMessageBox.AcceptRole,
        )
        reboot_btn.setToolTip(
            f"POST /api/system/reboot on {host}. Server schedules a "
            f"systemd reboot ~3 s after replying so the HTTP response "
            f"reaches the client cleanly."
        )
        later_btn = msg.addButton(
            "I'll Reboot Later", QMessageBox.RejectRole,
        )
        later_btn.setToolTip(
            "Close this dialog. Reboot the server manually (sudo reboot) "
            "when you're ready, then re-run Make DPDK Ready."
        )
        msg.setDefaultButton(reboot_btn)
        msg.exec_()

        if msg.clickedButton() is reboot_btn:
            self._trigger_reboot()

    def _on_reboot_request(self) -> None:
        """v0.5.34: handler for the persistent 'Reboot Server…' button.

        Distinct from _prompt_reboot (which is the IOMMU-step-success
        prompt) because the manual button can fire at ANY time —
        before a run, mid-run, or after a successful Make DPDK Ready.
        The confirmation message is intentionally generic (no
        IOMMU-specific framing) so it fits all use cases.
        """
        host = self._server_url
        for prefix in ("http://", "https://"):
            if host.startswith(prefix):
                host = host[len(prefix):]
                break
        host = host.rstrip("/").split(":")[0]

        msg = QMessageBox(self)
        msg.setIcon(QMessageBox.Warning)
        msg.setWindowTitle("Reboot Server")
        msg.setText(f"<b>Reboot {host} now?</b>")
        msg.setInformativeText(
            "POST /api/system/reboot will be sent. The server replies "
            "first, then schedules a systemd reboot ~3 s later so the "
            "HTTP response reaches you cleanly.\n\n"
            "All in-flight traffic-generator sessions, RDMA tests, "
            "and DPDK installs on this server will be terminated.\n\n"
            "If a Make DPDK Ready install is currently running, you "
            "MUST cancel it first — the script's transient systemd "
            "unit (v0.5.33) survives a server-process restart but "
            "NOT a full host reboot.\n\n"
            "Proceed?"
        )
        reboot_btn = msg.addButton("Reboot Now", QMessageBox.AcceptRole)
        cancel_btn = msg.addButton("Cancel", QMessageBox.RejectRole)
        msg.setDefaultButton(cancel_btn)
        msg.exec_()
        if msg.clickedButton() is reboot_btn:
            self._trigger_reboot()

    def _trigger_reboot(self) -> None:
        """POST /api/system/reboot and surface the result. The server
        replies first, then schedules the reboot — so we should see a
        2xx, then the server goes away shortly after. Run async via
        the same _api_worker to keep the UI responsive."""
        self._detail.setText(
            "<b>Reboot requested.</b> POST /api/system/reboot — server "
            "will reply, then disappear ~3 s later. Wait for it to "
            "come back, then re-run Make DPDK Ready."
        )
        Worker = _api_worker()
        w = Worker(
            method="POST",
            url=f"{self._server_url}/api/system/reboot",
            json={},
            timeout=10,
        )
        # Through a function, which keeps the dialog: a refusal is told also
        # when it is closed by then.
        w.done.connect(lambda data, err: self._on_reboot_response(data, err))
        self._workers.append(w)
        w.start()

    def _on_reboot_response(self, data, err) -> None:
        """Handle the reply from /api/system/reboot. 404 means the
        server's too old (pre-v0.5.2) and the operator must reboot
        manually."""
        err = answer_error(data, err)
        window = self if self.isVisible() else self.parent()
        if err:
            if isinstance(data, dict) and data.get("_status_code") == 404:
                # Pre-v0.5.2 server — no /api/system/reboot endpoint.
                # Tell the operator how to reboot manually.
                QMessageBox.warning(
                    window, "Reboot Endpoint Missing",
                    "This server is too old to support remote reboot "
                    "(no /api/system/reboot — added in v0.5.2).\n\n"
                    "Reboot manually:\n"
                    f"  ssh root@{self._server_url} 'sudo reboot'\n\n"
                    "Then re-run Make DPDK Ready.",
                )
            else:
                QMessageBox.warning(
                    window, "Reboot Request Failed",
                    f"POST /api/system/reboot returned an error:\n\n"
                    f"{err}\n\n"
                    f"Reboot the server manually and re-run Make DPDK "
                    f"Ready when it's back up.",
                )
            self._detail.setText("<b>The server was not rebooted.</b>")
            return
        # Success — server is rebooting.
        self._detail.setText(
            "<b>✓ Reboot scheduled.</b> Server replied OK and will "
            "restart in ~3 s. Wait for it to come back online "
            "(typically 30–60 s), then re-run <i>Make DPDK Ready</i> "
            "— the wizard will skip the IOMMU step (now active) and "
            "continue from there."
        )

    # ─────────────── INSTALL_DPDK completion polling (v0.5.17)

    def _start_install_dpdk_poll(self, action: Action, row: _StepRow) -> None:
        """v0.5.17: kick off a QTimer that polls
        /api/admin/install_dpdk/log every 5 s until `running=False`,
        then resumes the wizard via _on_install_dpdk_complete().

        Why polling not a streamed log: the GET returns a JSON envelope
        with `running` + `return_code` already parsed; we don't need
        the log body for the wizard step (the detail pane only needs
        progress phase if available). The Make DPDK Ready dialog
        intentionally stays minimal — operators wanting the live log
        can click Tools → DPDK → Show Install Log separately.

        On each poll, update the detail pane with the parsed phase
        from the server response (server-side already parses
        Step N/total + ninja % from the log)."""
        # Store enough context for the timer callback to resume the
        # wizard state machine correctly when the install completes.
        self._install_poll_action = action
        self._install_poll_row = row
        self._install_poll_consecutive_errors = 0
        self._install_poll_no_result = 0
        self._install_poll_log_offset = 0
        # v0.5.19: track elapsed + compute ETA from progress %.
        # `time.monotonic()` is wall-clock-independent so a host
        # clock jump during the install doesn't poison the math.
        import time as _t
        self._install_poll_start_monotonic = _t.monotonic()
        # 5 s cadence: install_dpdk.sh is many minutes long; tighter
        # would just generate noise.
        self._install_poll_timer = QTimer(self)
        self._install_poll_timer.setInterval(5000)
        self._install_poll_timer.timeout.connect(self._poll_install_dpdk_log)
        self._install_poll_timer.start()
        # Fire once immediately too — no need to wait 5 s for the
        # first phase update.
        self._poll_install_dpdk_log()

    def _poll_install_dpdk_log(self) -> None:
        """Fire one GET against /api/admin/install_dpdk/log via the
        existing async _api_worker, then dispatch to
        _on_install_dpdk_log_response()."""
        Worker = _api_worker()
        # Pass `offset` so the server only ships bytes since last poll
        # — the server already supports this (see api_admin_install_dpdk_log).
        offset = getattr(self, "_install_poll_log_offset", 0)
        w = Worker(
            method="GET",
            url=f"{self._server_url}/api/admin/install_dpdk/log?offset={offset}",
            timeout=10,
        )
        w.done.connect(self._on_install_dpdk_log_response)
        self._workers.append(w)
        w.start()

    def _on_install_dpdk_log_response(self, data, err) -> None:
        """Handle one /api/admin/install_dpdk/log response.

        On running=False, stop the timer and resume the wizard:
          - return_code == 0 → step ✓, advance
          - return_code != 0 → step ✗, surface error in detail pane
          - return_code == None (race) → wait one more tick

        Tolerate transient request errors: if 3 polls in a row fail
        with HTTP errors (server flapping, network blip), give up and
        mark the step as ✗ with the error. Single transient errors
        are absorbed silently."""
        action = getattr(self, "_install_poll_action", None)
        row = getattr(self, "_install_poll_row", None)
        if action is None or row is None:
            # Shouldn't happen — _start_install_dpdk_poll sets both.
            return

        err = install_error(data, err)
        if err:
            self._install_poll_consecutive_errors += 1
            if self._install_poll_consecutive_errors >= 3:
                self._stop_install_dpdk_poll()
                row.set_state("fail", f"log poll failed: {err}"[:120])
                self._detail.setText(
                    f"<span style='color:#b91c1c;'>"
                    f"Lost contact with /api/admin/install_dpdk/log "
                    f"after 3 consecutive errors: {err}<br>"
                    f"The install MAY still be running on the server "
                    f"— check <code>journalctl</code> or the log file "
                    f"path shown earlier.</span>"
                )
                self._run_btn.setText("Retry")
                self._run_btn.setEnabled(True)
                self._close_btn.setText("Close")
            return
        # Successful response — reset the error counter.
        self._install_poll_consecutive_errors = 0
        data = data or {}

        # Update phase in detail pane (server parses this from the
        # log on its side).
        phase = data.get("phase") or {}
        if phase:
            cur = phase.get("current_step")
            total = phase.get("total_steps")
            step_name = phase.get("step_name") or ""
            ninja_pct = phase.get("ninja_progress")
            overall_pct = phase.get("overall_pct")
            bits = []
            if cur and total:
                bits.append(f"Step {cur}/{total}")
            if step_name:
                bits.append(step_name)
            if ninja_pct is not None:
                bits.append(f"ninja {ninja_pct}%")
            if overall_pct is not None:
                bits.append(f"~{overall_pct}% overall")
            # v0.5.19: append elapsed + ETA based on overall_pct
            # progression. ETA = elapsed × (100 - pct) / pct.
            # Skip the ETA before 5% (the early-build phase is
            # apt + clone, doesn't progress overall_pct yet so
            # the estimate would be wildly off).
            import time as _t
            start = getattr(self, "_install_poll_start_monotonic", None)
            if start:
                elapsed_s = int(_t.monotonic() - start)
                elapsed_str = _fmt_mmss(elapsed_s)
                bits.append(f"elapsed {elapsed_str}")
                if overall_pct and overall_pct >= 5:
                    remaining_s = int(
                        elapsed_s * (100 - overall_pct) / overall_pct
                    )
                    if 0 < remaining_s < 3600:
                        bits.append(f"ETA ~{_fmt_mmss(remaining_s)}")
            if bits:
                self._detail.setText(
                    f"<b>Installing DPDK runtime + building tx_worker</b><br>"
                    f"{' · '.join(bits)}"
                )

        # Advance the log offset so the next poll only ships new bytes.
        if "log_size" in data:
            self._install_poll_log_offset = int(data.get("log_size") or 0)

        # Still running? Keep polling.
        if data.get("running"):
            return

        rc = data.get("return_code")
        if rc is None:
            # Race: server says not running but no return_code yet. A server
            # that restarted meanwhile never has one, so ask only a few
            # times more.
            self._install_poll_no_result += 1
            if self._install_poll_no_result < 3:
                return
        # Done. Stop the timer and decide ✓ vs ✗ based on return_code.
        self._stop_install_dpdk_poll()
        if rc == 0 or rc == INSTALL_NEEDS_REBOOT:
            self._step_ok(action, row)
            self._detail.setText(
                f"<b>✓ DPDK installed.</b> Continuing with remaining steps."
            )
            self._step_idx += 1
            self._advance()
        elif rc is None:
            self._step_failed(
                row, "the result of the install is not known",
                "The server does not know how the install ended; it may "
                "have restarted. Close this window and open it again to see "
                "what is installed.",
            )
        else:
            row.set_state("fail", f"install_dpdk.sh exit {rc}")
            # v0.5.20: render the log tail inline in the detail pane
            # so the operator sees the actual failure reason without
            # ssh-ing to the server. The server's response already
            # includes a `log` field with the last 64 KiB; we render
            # the last ~30 lines + path + exit code.
            log_full = data.get("log") or ""
            log_path = data.get("log_path") or "(unknown)"
            # Keep last 30 lines (avoid drowning the dialog in build
            # spew). Operators wanting more can ssh + cat the file.
            tail_lines = log_full.splitlines()[-30:]
            tail_html = (
                "<pre style='background:#111827; color:#f3f4f6; "
                "padding:8px; border-radius:4px; font-size:11px; "
                "white-space:pre-wrap;'>"
                + "\n".join(
                    # Escape HTML so a stray '<' in the log doesn't
                    # break the QTextBrowser render.
                    line.replace("&", "&amp;")
                        .replace("<", "&lt;")
                        .replace(">", "&gt;")
                    for line in tail_lines
                )
                + "</pre>"
            )
            self._detail.setText(
                f"<span style='color:#b91c1c;'>"
                f"<b>install_dpdk.sh exited with code {rc}.</b></span>"
                f"<br><b>Log file on server:</b> "
                f"<code>{log_path}</code>"
                f"<br><b>Common causes:</b> apt timeout, network "
                f"unreachable during DPDK source clone, missing dev "
                f"packages, libpcap-dev/libnuma-dev not installed."
                f"<br><br><b>Last {len(tail_lines)} log lines:</b>"
                f"{tail_html}"
                f"<p style='color:#6b7280; font-size:11px;'>"
                f"Click <b>Retry</b> after fixing, or ssh to the "
                f"server and tail "
                f"<code>{log_path}</code> for full context.</p>"
            )
            self._run_btn.setText("Retry")
            self._run_btn.setEnabled(True)
            self._close_btn.setText("Close")

    def _stop_install_dpdk_poll(self) -> None:
        """Stop the timer + clear the per-poll state. Safe to call
        multiple times."""
        try:
            timer = getattr(self, "_install_poll_timer", None)
            if timer is not None:
                timer.stop()
                self._install_poll_timer = None
        except Exception:
            pass
        self._install_poll_action = None
        self._install_poll_row = None

    # ─────────────────────────────── bind step (special: NIC picker)

    def _run_bind_step(self, action: Action, row: _StepRow) -> None:
        """Fetch interfaces, show picker, then run bind."""
        if self._picked is not None:
            # Picked before, and the steps it needed are done now.
            self._bind_card(action, row, self._card_name(self._picked),
                            self._picked)
            return
        Worker = _api_worker()
        w = Worker(
            method="GET",
            url=f"{self._server_url}/api/dpdk/interfaces",
            timeout=15,
        )
        w.done.connect(
            lambda data, err, a=action, r=row: self._on_interfaces_for_bind(a, r, data, err)
        )
        self._workers.append(w)
        w.start()

    def _on_interfaces_for_bind(self, action: Action, row: _StepRow,
                                data, err) -> None:
        error = answer_error(data, err)
        if error:
            self._step_failed(row, error, f"The cards of the server could "
                                          f"not be listed: {error}")
            return
        interfaces = data.get("interfaces") or []
        if not interfaces:
            self._step_failed(row, "no interfaces reported by server",
                              "The server found no network cards.")
            return

        # v0.3.11: chain a bind-history fetch so we can show the
        # pre-bind kernel name for vfio-pci-bound NICs. The picker
        # otherwise renders bound rows as "0000:22:00.0 · (no
        # interface)" which is correct but useless. The server's
        # /admin portal does the same join client-side; we mirror
        # it here. History fetch failure is non-fatal — we fall back
        # to showing the raw BDF.
        Worker = _api_worker()
        w = Worker(
            method="GET",
            url=f"{self._server_url}/api/admin/bind_history",
            timeout=5,
        )
        w.done.connect(
            lambda hist_data, hist_err, a=action, r=row, ifaces=interfaces:
                self._on_bind_history_ready(a, r, ifaces, hist_data, hist_err)
        )
        self._workers.append(w)
        w.start()

    def _on_bind_history_ready(self, action, row, interfaces,
                                hist_data, hist_err):
        """History fetch came back — merge and open picker."""
        if hist_err:
            logger.debug(
                f"[MAKE READY] bind_history fetch failed (non-fatal): "
                f"{hist_err}"
            )
            history = {}
        else:
            history = (hist_data or {}).get("history") or {}
        if history:
            interfaces = augment_with_bind_history(interfaces, history)

        default = pick_default_bind_target(
            interfaces, management_iface=self._mgmt_iface,
        )
        # Tiny NIC-picker sub-dialog. Inline rather than its own file
        # because it's tightly coupled to this flow.
        #
        # v0.3.11 sizing fix: user reported the picker was too wide
        # under Blast a DPDK Flow. Cap the dialog + combo width and
        # word-wrap the help label so a long iface name like
        # `enp13s0f0np0  ·  driver=mlx5_core  ·  link=up  ·  ip=… ·
        # BIFURCATED — no bind needed` can't push the dialog past
        # 640 px. Combo's view ellide-mode trims long items in the
        # closed state; the dropdown still shows the full text.
        picker = QDialog(self)
        picker.setWindowTitle("Pick NIC to Bind")
        picker.setMinimumWidth(440)
        picker.setMaximumWidth(640)
        pv = QVBoxLayout(picker)
        help_lbl = QLabel(
            "Select the NIC for DPDK traffic. The picker hides "
            "software interfaces (lo, br, bond, vnet, tun, tap, "
            "veth…) because DPDK has no PMD for them. <b>MGMT</b> "
            "marks the management card: binding it would disconnect "
            "this client. <b>NVIDIA/Mellanox</b> cards (mlx4/mlx5) "
            "need no bind, no IOMMU and no vfio: they stay with their "
            "Linux driver. Cards from Intel, Broadcom or AMD are bound "
            "to vfio-pci and need IOMMU."
        )
        help_lbl.setWordWrap(True)
        pv.addWidget(help_lbl)
        combo = QComboBox()
        combo.setMaximumWidth(620)
        combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        combo.setMinimumContentsLength(40)
        combo.view().setTextElideMode(Qt.ElideRight)
        listed = []
        for i in interfaces:
            if not isinstance(i, dict):
                continue
            name = (i.get("name") or i.get("interface") or "").strip().lstrip("• ").strip()
            if not name:
                continue
            # v0.3.11 driver-aware filtering: hide unbindable
            # virtual ifaces entirely so they can't be picked by
            # mistake. The orchestrator's classifier is the single
            # source of truth.
            cls = classify_iface_driver(i)
            if cls == "virtual":
                continue
            driver = i.get("driver", "—")
            link = link_text(i)
            ip = i.get("ipv4") or i.get("ipv6") or ""
            is_mgmt = is_management_card(i, self._mgmt_iface)
            # Compact format — drop the "driver=" / "link=" prefixes
            # (column position carries the meaning) and shorten the
            # badge text. Cuts ~30 chars off the typical row.
            # For bound NICs with bind-history, the driver column
            # reads "was tg3" to identify which NIC this used to be.
            previous_driver = i.get("previous_driver") or ""
            if cls == "bound" and previous_driver:
                drv_str = f"was {previous_driver}"
            else:
                drv_str = str(driver)
            label_bits = [name, drv_str, str(link)]
            if ip:
                label_bits.append(str(ip))
            if cls == "bound":
                label_bits.append("BOUND")
            elif cls == "bifurcated":
                label_bits.append("bifurcated (no bind)")
            if is_mgmt:
                label_bits.append("MGMT")
            if not has_dpdk_driver(i):
                label_bits.append("no DPDK driver")
            # `name` here may have "(DPDK)" suffix if augment_with_
            # bind_history rewrote it; use the original pre-bind name
            # as the combo's data so callers downstream still see the
            # bare iface name (not "eno8303 (DPDK)").
            combo_data = i.get("_pre_bind_name") or name
            combo.addItem(" · ".join(label_bits), combo_data)
            listed.append(i)
            if combo_data == default and cls not in ("bound",) and not is_mgmt:
                combo.setCurrentIndex(combo.count() - 1)
        pv.addWidget(combo)

        pbtns = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel,
        )
        pbtns.accepted.connect(picker.accept)
        pbtns.rejected.connect(picker.reject)
        pv.addWidget(pbtns)

        if picker.exec_() != QDialog.Accepted:
            row.set_state("skip", "cancelled by operator")
            # v0.5.36: the action row updates to "cancelled by
            # operator", but pre-fix the _detail pane below still
            # said "Running: Bind a NIC to vfio-pci…" — operator-
            # confusing because the dialog is no longer running
            # anything. Update _detail to match the action-row
            # state.
            self._detail.setText(
                "<b>NIC bind cancelled.</b> No NIC was bound to "
                "vfio-pci. DPDK itself is installed. NVIDIA/Mellanox "
                "cards can be used as they are; any other card must be "
                "bound first. To bind later, click <i>Run All Steps</i> "
                "again, or use <b>Tools → DPDK → Advanced → Bind "
                "Interface…</b>."
            )
            self._run_btn.setText("Run All Steps")
            self._run_btn.setEnabled(True)
            return

        chosen = combo.currentData()
        if not chosen:
            row.set_state("fail", "no NIC selected")
            self._detail.setText(
                "<b>No NIC selected.</b> The picker returned an "
                "empty selection. Click <i>Retry</i> to choose a "
                "NIC from the dropdown, or <i>Cancel</i> to abort."
            )
            self._run_btn.setText("Retry")
            self._run_btn.setEnabled(True)
            return

        meta = listed[combo.currentIndex()]
        never = why_not_usable(meta, self._mgmt_iface)
        if never:
            self._step_failed(row, f"{chosen} can't be used",
                              f"{chosen} can't be used: {never}. Choose "
                              f"another card.")
            return
        if card_needs_vfio(meta) and missing_for_vfio_cards(self._status):
            # Such a card can't send yet. Its steps change how the server
            # boots, so they are shown first and wait for a click.
            missing = ", ".join(missing_for_vfio_cards(self._status))
            self._picked = meta
            self._show_plan()
            self._detail.setText(
                f"<b>{html.escape(chosen)} needs more before DPDK can use "
                f"it: {missing}.</b><br><br>These steps were added to the "
                f"list. IOMMU needs a reboot of the server. Click <b>Run "
                f"All Steps</b> to go on, or close this window to leave the "
                f"server as it is."
            )
            self._close_btn.setText("Close")
            return
        self._bind_card(action, row, chosen, meta)

    @staticmethod
    def _card_name(meta: dict) -> str:
        """The Linux name, also for a card that DPDK owns ("eno1 (DPDK)")."""
        return (meta.get("_pre_bind_name") or meta.get("name")
                or meta.get("interface") or "").strip().lstrip("• ").strip()

    def _bind_card(self, action: Action, row: _StepRow,
                   chosen: str, meta: dict) -> None:
        """Bind the chosen card, or note why it needs no bind."""
        self._bound_iface = chosen
        self._used_card = meta
        action.body["interface"] = chosen
        if re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]",
                        str(meta.get("pci") or "")):
            action.body["pci"] = meta["pci"]

        # v0.3.11: short-circuit for bifurcated Mellanox NICs.
        # mlx4/mlx5 keep their kernel driver loaded and DPDK runs
        # alongside via RDMA verbs — there's no vfio-pci bind to
        # perform. Mark the step done and proceed without HTTP. A card
        # that is bound already needs none either.
        kind = classify_iface_driver(meta)
        if kind in ("bifurcated", "bound"):
            self._step_ok(action, row, f"{chosen} — " + (
                "bifurcated (no rebind needed)" if kind == "bifurcated"
                else "bound already"))
            self._step_idx += 1
            self._advance()
            return

        # Standard bindable NIC — POST to /api/dpdk/bind.
        Worker = _api_worker()
        w = Worker(
            method="POST",
            url=f"{self._server_url}/api/dpdk/bind",
            json=action.body,
            timeout=60,
        )
        w.done.connect(
            lambda data, err, a=action, r=row: self._on_bind_done(a, r, chosen, data, err)
        )
        self._workers.append(w)
        w.start()

    def _on_bind_done(self, action: Action, row: _StepRow,
                      iface: str, data, err) -> None:
        # The next try asks for the card again.
        self._picked = None
        error = answer_error(data, err)
        if error:
            self._bound_iface = self._used_card = None
            self._step_failed(row, f"{iface} was not bound",
                              f"{iface} was not bound. {error}")
            return
        self._used_card = {**(self._used_card or {}), "name": iface,
                           "driver": "vfio-pci"}
        self._step_ok(action, row, f"bound {iface}")
        self._step_idx += 1
        self._advance()

    # ─────────────────────────────── completion

    def _on_all_done(self) -> None:
        """All steps ran. Ask the server once more: "ready" must be true
        for the card that was chosen, not only for the answers so far."""
        self._detail.setText("All steps completed. Checking the server…")
        Worker = _api_worker()
        w = Worker(
            method="GET",
            url=f"{self._server_url}/api/dpdk/status",
            timeout=15,
        )
        w.done.connect(self._on_final_status)
        self._workers.append(w)
        w.start()

    def _on_final_status(self, data, err) -> None:
        self._run_btn.setEnabled(False)
        self._close_btn.setText("Close")
        error = status_error(data, err)
        if error:
            self._detail.setText(
                f"<span style='color:#b91c1c;'>All steps completed, but the "
                f"server could not be checked again: {html.escape(error)}"
                f"</span><br>Open this window again to see its state."
            )
            return
        name = html.escape(self._bound_iface or "—")
        if not is_dpdk_ready(data, card=self._used_card or {}):
            missing = ", ".join(missing_parts(
                data, card=self._used_card or {}))
            self._detail.setText(
                f"<span style='color:#b91c1c;'><b>DPDK is not ready on "
                f"<code>{name}</code>.</b></span> Still missing: "
                f"{html.escape(missing or 'the card is not bound')}. "
                f"{html.escape(reboot_note(data))}"
            )
            return
        how = ("It stays with its Linux driver."
               if not card_needs_vfio(self._used_card)
               else "It is bound to vfio-pci.")
        self._detail.setText(
            f"<span style='color:#166534;'><b>✓ DPDK is ready.</b></span> "
            f"All steps completed. Card: <code>{name}</code>. {how}"
        )
        self._run_btn.setText("Done")
        self.finished_ready.emit(self._bound_iface)

    # ─────────────────────────────── v0.3.11 fixes

    def _use_hugepages(self, *_) -> bool:
        """Put the number that is in the box now into its step. False when
        there is no such step."""
        found = set_hugepages(
            self._actions, self._hugepages.value(),
            1048576 if self._hugepage_1gb.isChecked() else 2048)
        for row in self._rows:
            row._render()
        return found

    def _on_hp_size_changed(self, using_1gb: bool) -> None:
        """When operator flips between 2 MB and 1 GB hugepages, reset
        the count to a sensible default for that size — 2 GB total
        either way. Avoids leaving the count at 1024 when switching
        to 1 GB (= 1 TB, nobody wants that)."""
        if using_1gb:
            self._hugepages.setValue(2)
            self._hugepages.setMaximum(64)
            self._hugepages.setSingleStep(1)
        else:
            self._hugepages.setMaximum(16384)
            self._hugepages.setSingleStep(128)
            self._hugepages.setValue(recommended_hugepages())

    def _on_unbind_request(self) -> None:
        """Bridge to the existing Tools→DPDK→Unbind Interface
        handler so the operator can revert a bound NIC without
        leaving the orchestrator dialog. We walk up the parent
        chain to find the main window; if not found, fall back to
        a hint dialog directing them to Tools→DPDK."""
        parent = self.parent()
        # The DPDK mixin's unbind handler is named
        # `unbind_interface_from_dpdk` (see dpdk_menu_actions.py).
        while parent is not None and not hasattr(
            parent, "unbind_interface_from_dpdk",
        ):
            parent = parent.parent() if hasattr(parent, "parent") else None
        if parent is None:
            QMessageBox.information(
                self, "Unbind NIC",
                "Use Tools → DPDK → Unbind Interface… to return a "
                "DPDK-bound NIC to the kernel driver.",
            )
            return
        try:
            parent.unbind_interface_from_dpdk()
        except Exception as exc:
            logger.warning(
                f"[MAKE READY] unbind bridge failed: {exc}"
            )
