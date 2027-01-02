"""DPDK Quick Start Wizard — v0.3.11 Phase 4.

QWizard for first-timers. Same orchestrator engine as the one-click
'Setup DPDK' dialog, but laid out as separate pages so the
operator sees what each step does before it runs:

  1. Welcome — what DPDK is + what this wizard does (~10 lines).
  2. Survey — POST GET /api/dpdk/status, render the result table
     ("install: ✓", "iommu: ✗ (not enabled in kernel cmdline)", …).
  3. Plan — show the ordered list of actions about to run with
     Skip checkboxes per row. Hugepage count is editable here.
  4. Run — live progress (same row-list widget as the one-click
     dialog), pauses on IOMMU reboot, opens NIC picker for bind.
  5. Done — summary + offer to open Blast a Flow if bind succeeded.

QWizard handles the Next/Back/Finish chrome. We supply pages.
"""

from __future__ import annotations

import html
import logging
import re
from typing import List, Optional

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtGui import QColor, QFontDatabase
from PyQt5.QtWidgets import (
    QCheckBox, QGroupBox, QHBoxLayout, QLabel, QListWidget,
    QListWidgetItem, QPushButton, QSpinBox, QVBoxLayout, QWidget,
    QWizard, QWizardPage,
)

from utils.dpdk_orchestrator import (
    INSTALL_NEEDS_REBOOT, ONLY_VFIO_CARDS, Action, ActionKind, answer_error,
    augment_with_bind_history, card_hint, card_needs_vfio,
    classify_iface_driver, hugepages_set, install_checks, install_error,
    install_reason, install_runs_already, is_dpdk_ready, missing_for_vfio_cards,
    missing_parts, part_state, plan, reboot_note, recommended_hugepages,
    set_hugepages, status_error, too_few_hugepages, why_not_usable,
)
from widgets.dpdk_cards import (
    ask_to_bind, ask_to_go_on, card_name, choose_card, color, colored,
    host_of,
)


logger = logging.getLogger(__name__)


def _api_worker():
    """Late import to avoid the menu_actions ↔ widget circular."""
    from traffic_client.dpdk_menu_actions import _DpdkApiWorker
    return _DpdkApiWorker


def _forget(workers: List) -> None:
    """Their answers have no place to go any more. The threads end by
    themselves. They never belong to a page: closing the wizard would destroy
    one that still runs, and Qt ends the client for that."""
    for w in workers:
        try:
            w.done.disconnect()
        except TypeError:
            pass            # nothing connected any more


def _fixed_font(size: int = 12):
    font = QFontDatabase.systemFont(QFontDatabase.FixedFont)
    font.setPixelSize(size)
    return font


# ─────────────────────────────────── pages

class _WelcomePage(QWizardPage):
    """Page 1 — what DPDK is and what we'll do. No input needed."""

    def __init__(self, server_url: str):
        super().__init__()
        self.setTitle("DPDK Quick Start")
        self.setSubTitle(
            f"Wizard for getting DPDK traffic flowing on "
            f"{server_url}."
        )
        v = QVBoxLayout(self)
        body = QLabel(
            "<p>DPDK (Data Plane Development Kit) lets the traffic "
            "generator transmit packets at line rate by bypassing "
            "the kernel network stack. To use it, the server needs:</p>"
            "<ul>"
            "<li><b>DPDK runtime + tx_worker</b> — installed binaries.</li>"
            "<li><b>Hugepages</b> allocated (typically 1024 × 2 MB).</li>"
            "</ul>"
            "<p><b>NVIDIA/Mellanox</b> cards need nothing more. Cards from "
            "<b>Intel, Broadcom or AMD</b> also need:</p>"
            "<ul>"
            "<li><b>IOMMU enabled</b> in the kernel cmdline "
            "(requires reboot the first time).</li>"
            "<li><b>vfio + vfio-pci</b> kernel modules loaded.</li>"
            "<li><b>The card bound</b> to vfio-pci.</li>"
            "</ul>"
            "<p>This wizard checks what's missing, runs the fixes in "
            "the right order, pauses for reboot if needed, and "
            "finishes with a card of your choice. Click "
            "<b>Next</b> to survey the server.</p>"
            "<p style='font-size:11px;'><b>When to use "
            "which entry point:</b><br/>"
            "&nbsp;&nbsp;• <b>This wizard</b> — first-time setup, "
            "step-by-step explanation.<br/>"
            "&nbsp;&nbsp;• <b>Setup DPDK…</b> — same engine, "
            "no narrative; for repeat use.<br/>"
            "&nbsp;&nbsp;• <b>Blast a Flow…</b> — setup, then a sample "
            "flow of 1500-byte UDP packets at line rate starts by itself "
            "(smoke test / demo).</p>"
        )
        body.setWordWrap(True)
        v.addWidget(body)


class _SurveyPage(QWizardPage):
    """Page 2 — fetch + display current status. Stashes the parsed
    status dict on the wizard so the Plan page can read it."""

    def __init__(self, server_url: str,
                 management_iface: Optional[str] = None):
        super().__init__()
        self.setTitle("Server Survey")
        self.setSubTitle(
            "Checking what's installed and configured on the server."
        )
        self._server_url = server_url.rstrip("/")
        self._mgmt_iface = management_iface
        self._status_data = None
        self._workers: List = []

        v = QVBoxLayout(self)
        self._summary = QLabel("Fetching DPDK status…")
        self._summary.setWordWrap(True)
        v.addWidget(self._summary)

        self._list = QListWidget()
        self._list.setFont(_fixed_font())
        v.addWidget(self._list, 1)

    def initializePage(self):
        """Kick the fetch when the page is shown. QWizard reuses
        pages so we re-fetch on every back→next round-trip."""
        self._stop()
        self._list.clear()
        self._status_data = None
        self._summary.setText("Fetching DPDK status…")
        Worker = _api_worker()
        w = Worker(
            method="GET",
            url=f"{self._server_url}/api/dpdk/status",
            timeout=10,
        )
        w.done.connect(self._on_status)
        self._workers.append(w)
        w.start()

    def cleanupPage(self):
        self._stop()
        super().cleanupPage()

    def _stop(self, *_result) -> None:
        """Back or closed."""
        _forget(self._workers)

    def _on_status(self, data, err):
        error = status_error(data, err)
        if error:
            self._summary.setText(colored(
                "bad", f"Failed to fetch status: "
                       f"{html.escape(error.rstrip('.'))}. "
                       f"Click Back to retry.", self))
            return
        # Which steps are needed depends on the cards, and the status answer
        # of many servers does not list them.
        Worker = _api_worker()
        w = Worker(
            method="GET",
            url=f"{self._server_url}/api/dpdk/interfaces",
            timeout=15,
        )
        w.done.connect(
            lambda cards, cards_err, status=data:
                self._on_cards(status, cards, cards_err)
        )
        self._workers.append(w)
        w.start()

    def _on_cards(self, data, cards_data, err):
        error = answer_error(cards_data, err)
        if error:
            logger.warning(f"[WIZARD] cards not known: {error}")
            cards = data.get("interfaces") or None
        else:
            cards = cards_data.get("interfaces") or []
        self._status_data = data
        self.wizard().setProperty("status_data", data)
        self.wizard().setProperty("cards", cards or [])

        hint = " ".join(filter(None, (
            card_hint(data, cards, management_iface=self._mgmt_iface),
            reboot_note(data),
        )))
        hint = f"<br><br>{html.escape(hint)}" if hint else ""
        if is_dpdk_ready(data, cards or [],
                         management_iface=self._mgmt_iface):
            self._summary.setText(
                colored("ok", "<b>✓ DPDK is already ready on this "
                              "server.</b>", self)
                + " The wizard will still let you bind another NIC or revisit any "
                "step — click Next to continue." + hint
            )
        else:
            self._summary.setText(
                "Survey complete. Status of each prerequisite is "
                "shown below. Click <b>Next</b> to review the action "
                "plan." + hint
            )

        # One row per prereq with ✓/✗ icon and short note.
        rows = [
            ("DPDK runtime installed", "dpdk_installed",
             f"v{data.get('dpdk_version') or '?'}"),
            ("tx_worker binary present", "tx_worker_exists",
             f"built {data.get('tx_worker_built') or '?'}"),
            ("IOMMU enabled", "iommu_enabled",
             str(data.get("iommu_details") or "")),
            ("vfio module loaded", "vfio_loaded", ""),
            ("vfio-pci module loaded", "vfio_pci_loaded", ""),
            ("Hugepages allocated", "hugepages_configured",
             f"{data.get('hugepages_available', 0)} × "
             f"{data.get('hugepage_size', '?')}"),
        ]
        for label, key, note in rows:
            ok = part_state(data, key, cards,
                            management_iface=self._mgmt_iface)
            if ok is None:
                note = f"off, {ONLY_VFIO_CARDS}"
            elif not ok and key in ("dpdk_installed", "tx_worker_exists"):
                note = ""
            self._add_row(ok, label, note)

        # Interface section. A card that needs no bind counts too.
        kinds = [classify_iface_driver(c) for c in cards or []
                 if isinstance(c, dict)]
        n_bound = kinds.count("bound")
        n_direct = kinds.count("bifurcated")
        if n_direct:
            self._add_row(True, f"{n_direct} NVIDIA/Mellanox card(s), "
                                f"no bind needed", "")
        self._add_row(True if n_bound else None if n_direct else False,
                      f"{n_bound} NIC(s) bound to vfio-pci", "")
        self.completeChanged.emit()

    def _add_row(self, ok: Optional[bool], label: str, note: str) -> None:
        icon, kind = {True: ("✓", "ok"), False: ("✗", "bad"),
                      None: ("—", "note")}[ok]
        item = QListWidgetItem(
            f"  {icon}  {label}" + (f"  — {note}" if note else ""))
        item.setForeground(QColor(color(kind, self)))
        self._list.addItem(item)

    def isComplete(self) -> bool:
        return self._status_data is not None


class _PlanPage(QWizardPage):
    """Page 3 — show the ordered action plan with Skip checkboxes
    + tunable hugepage count. Operator confirms here before any
    state-changing call fires."""

    def __init__(self, server_url: str,
                 management_iface: Optional[str] = None):
        super().__init__()
        self.setTitle("Action Plan")
        self.setSubTitle(
            "Review the steps the wizard will run. Uncheck any "
            "step to skip it."
        )
        self._server_url = server_url
        self._mgmt_iface = management_iface
        self._step_checks: List[QCheckBox] = []
        self._actions: List[Action] = []

        v = QVBoxLayout(self)
        intro = QLabel(
            "Each step runs only if the previous one succeeded. "
            "The IOMMU step requires a reboot — the wizard will "
            "pause and prompt you, and you'll need to re-run it "
            "after the reboot to continue."
        )
        intro.setWordWrap(True)
        v.addWidget(intro)

        # Hugepage tuner.
        hp_row = QHBoxLayout()
        hp_row.addWidget(QLabel("Hugepages (2 MB each):"))
        self._hugepages = QSpinBox()
        self._hugepages.setMinimum(64)
        self._hugepages.setMaximum(16384)
        self._hugepages.setSingleStep(128)
        self._hugepages.setValue(recommended_hugepages())
        self._hugepages.valueChanged.connect(self._use_hugepages)
        hp_row.addWidget(self._hugepages)
        self._hugepages_there = QLabel("")
        self._hugepages_there.hide()
        hp_row.addWidget(self._hugepages_there)
        hp_row.addStretch(1)
        v.addLayout(hp_row)

        # Plan group (filled on initializePage).
        self._plan_group = QGroupBox("Steps")
        self._plan_layout = QVBoxLayout(self._plan_group)
        v.addWidget(self._plan_group, 1)

    def initializePage(self):
        """Recompute the plan from the survey's status_data each
        time the page is shown — handles back→tweak→next."""
        status = self.wizard().property("status_data") or {}
        self._actions = plan(
            status,
            interfaces=self.wizard().property("cards") or [],
            management_iface=self._mgmt_iface,
        )

        there = not set_hugepages(self._actions, self._hugepages.value())
        self._hugepages.setHidden(there)
        self._hugepages_there.setText(hugepages_set(status))
        self._hugepages_there.setVisible(there)

        # Clear previous checkboxes (back→next case).
        while self._plan_layout.count():
            item = self._plan_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._step_checks = []

        if not self._actions:
            lbl = QLabel(colored("ok", "Nothing to do — DPDK is already "
                                       "fully set up.", self))
            lbl.setWordWrap(True)
            self._plan_layout.addWidget(lbl)
            return

        for action in self._actions:
            cb = QCheckBox(action.label)
            cb.setChecked(True)
            if action.needs_reboot:
                cb.setToolTip(
                    "This step modifies the kernel cmdline. "
                    "Reboot required after the wizard finishes."
                )
            self._step_checks.append(cb)
            self._plan_layout.addWidget(cb)

        # Stash the (possibly trimmed) plan for the Run page.
        self.wizard().setProperty("planned_actions", self._actions)

    def validatePage(self) -> bool:
        """Strip out unchecked steps before handing to Run page."""
        kept = [
            a for a, cb in zip(self._actions, self._step_checks)
            if cb.isChecked()
        ]
        self.wizard().setProperty("planned_actions", kept)
        return True

    def _use_hugepages(self, count: int) -> None:
        """Another number: in its step, and that step has to run again."""
        set_hugepages(self._actions, count)
        for action, box in zip(self._actions, self._step_checks):
            box.setText(action.label)
        status = dict(self.wizard().property("status_data") or {})
        status["hugepages_configured"] = False
        self.wizard().setProperty("status_data", status)


class _RunPage(QWizardPage):
    """Page 4 — execute the plan with live row updates. Reuses the
    same status icons + bind-picker the one-click dialog uses."""

    # Icon glyphs (shared with MakeDpdkReadyDialog — keep in sync).
    _OK = "✓"
    _WARN = "!"
    _PENDING = "○"
    _RUNNING = "◐"
    _FAIL = "✗"
    _SKIP = "—"

    def __init__(self, server_url: str, management_iface: Optional[str],
                 selected_iface: Optional[str] = None):
        super().__init__()
        self.setTitle("Running")
        self.setSubTitle("Executing each step in order.")
        self._server_url = server_url.rstrip("/")
        self._mgmt_iface = management_iface
        self._selected_iface = selected_iface   # in the server tree
        self._notes: List[str] = []     # what went less well than asked
        self._actions: List[Action] = []
        self._rows: List[QListWidgetItem] = []
        self._step_idx = 0
        self._bound_iface: Optional[str] = None
        # The card the user picked, as this server listed it. Set before the
        # bind step only when that card needed more steps first.
        self._picked: Optional[dict] = None
        self._used_card: Optional[dict] = None
        # The survey's status, with the steps done since.
        self._status: dict = {}
        self._workers: List = []
        self._done = False

        v = QVBoxLayout(self)
        self._list = QListWidget()
        self._list.setFont(_fixed_font())
        v.addWidget(self._list, 1)

        self._detail = QLabel("")
        self._detail.setWordWrap(True)
        v.addWidget(self._detail)

        # Shown when the user has to say how it goes on: after a failed step
        # and when the picked card needs more steps.
        self._go_on_btn = QPushButton("Try again")
        self._go_on_btn.clicked.connect(self._on_go_on)
        self._go_on_btn.hide()
        v.addWidget(self._go_on_btn)
        # While the installer runs. The Cancel of the wizard only closes it.
        from widgets.tool_install_dialog import CancelButton
        self._cancel_btn = CancelButton("DPDK", lambda: (self._server_url, "dpdk", host_of(self._server_url)),
                                        self._ask_install)
        self._cancel_btn.says.connect(self._on_cancel_says)
        v.addWidget(self._cancel_btn)

    def initializePage(self):
        self._status = dict(self.wizard().property("status_data") or {})
        self._picked = self._used_card = self._bound_iface = None
        self._notes = []
        self.wizard().setProperty("bound_iface", None)
        self.wizard().setProperty("done_text", "")
        # After Back and Next: the steps that worked are not run again.
        self._fill([
            a for a in self.wizard().property("planned_actions") or []
            if not a.satisfies_keys
            or not all(self._status.get(k) for k in a.satisfies_keys)])
        if not self._actions:
            self._detail.setText(
                "Nothing to do. Click Next to finish."
            )
            self._done = True
            self.completeChanged.emit()
            return
        self._advance()

    def cleanupPage(self):
        self._stop()
        super().cleanupPage()

    def _fill(self, actions: List[Action]) -> None:
        """Show these steps, none of them done yet."""
        self._go_on_btn.hide()
        self._actions = actions
        self._rows = []
        self._list.clear()
        for action in self._actions:
            item = QListWidgetItem(
                f"  {self._PENDING}  {action.label}"
            )
            item.setForeground(QColor(color("note", self)))
            self._list.addItem(item)
            self._rows.append(item)
        self._step_idx = 0
        self._done = False

    def _on_go_on(self) -> None:
        self._go_on_btn.hide()
        self._advance()

    def isComplete(self) -> bool:
        return self._done

    def _step_failed(self, short: str, text: str) -> None:
        """Mark the current step as failed and say why, in the server's
        words. "Try again" goes on with this step."""
        self._set_row(self._step_idx, "fail", " ".join(short.split())[:120])
        text = html.escape(text.strip()).replace("\n", "<br>")
        self._detail.setText(
            colored("bad", text, self) + f"<br/>Click <b>Try "
            f"again</b>, or Back to revise the plan, or Cancel to exit."
        )
        self._go_on_btn.setText("Try again")
        self._go_on_btn.show()

    def _step_ok(self, note: str = "") -> None:
        """Mark the current step as done, and remember what it changed."""
        action = self._actions[self._step_idx]
        self._set_row(self._step_idx, "ok", note)
        if not action.needs_reboot:
            self._status.update(dict.fromkeys(action.satisfies_keys, True))
            self.wizard().setProperty("status_data", dict(self._status))

    def _set_row(self, idx: int, state: str, note: str = ""):
        icon = {
            "pending": self._PENDING, "running": self._RUNNING,
            "ok":      self._OK,      "fail":    self._FAIL,
            "skip":    self._SKIP,    "warn":    self._WARN,
        }.get(state, self._PENDING)
        action = self._actions[idx]
        suffix = f"  — {note}" if note else ""
        self._rows[idx].setText(f"  {icon}  {action.label}{suffix}")
        self._rows[idx].setForeground(QColor(color({
            "running": "busy", "ok": "ok", "warn": "warn", "fail": "bad",
        }.get(state, "note"), self)))

    def _advance(self):
        if self._step_idx >= len(self._actions):
            self._on_all_done()
            return
        action = self._actions[self._step_idx]
        self._set_row(self._step_idx, "running")
        self._list.scrollToItem(self._rows[self._step_idx])
        self._detail.setText(f"Running: {action.label}…")

        if action.kind == ActionKind.BIND_INTERFACE:
            self._run_bind()
            return

        if action.kind == ActionKind.INSTALL_DPDK:
            self._check_install()
            return
        self._send(action)

    def _check_install(self) -> None:
        """Ask the server whether DPDK can be installed there, before the
        install starts."""
        self._detail.setText(
            "Checking whether DPDK can be installed on this server: internet, "
            "packages, disk space, memory, cards…")
        w = _api_worker()(
            method="GET",
            url=f"{self._server_url}/api/admin/install_checks/dpdk?fresh=1",
            timeout=120,
        )
        w.done.connect(self._on_install_checks)
        self._workers.append(w)
        w.start()

    def _on_install_checks(self, data, err) -> None:
        found = install_checks(data, err)
        if found and not found.get("can_start"):
            stops = [c for c in found["checks"] if c.get("state") == "stop"]
            self._step_failed(str(found.get("summary") or ""), "\n".join(
                f"{c.get('name')}: {c.get('text')} {c.get('fix') or ''}".strip()
                for c in stops))
            return
        self._send(self._actions[self._step_idx])

    def _send(self, action: Action) -> None:
        Worker = _api_worker()
        timeout = 600 if action.kind == ActionKind.INSTALL_DPDK else 60
        w = Worker(
            method=action.method,
            url=f"{self._server_url}{action.endpoint}",
            json=action.body,
            timeout=timeout,
        )
        w.done.connect(self._on_step_done)
        self._workers.append(w)
        w.start()

    def _on_step_done(self, data, err):
        action = self._actions[self._step_idx]
        runs = (action.kind == ActionKind.INSTALL_DPDK
                and install_runs_already(data))     # then wait for that one
        error = "" if runs else answer_error(data, err)
        if error:
            self._step_failed(error, f"{action.label} failed: {error}")
            return
        if action.kind == ActionKind.INSTALL_DPDK:
            # The server has only started the install. The next steps need
            # its result, and the server refuses them while it runs.
            self._wait_for_install()
            return
        self._step_ok()
        few = too_few_hugepages(data) \
            if action.kind == ActionKind.ALLOCATE_HUGEPAGES else ""
        if few:
            # Often enough for a test, so it goes on, but no tick.
            self._set_row(self._step_idx, "warn", few)
            self._notes.append(few)
        if action.needs_reboot:
            from PyQt5.QtWidgets import QMessageBox
            self._detail.setText(
                "<b>Reboot required.</b> IOMMU has been enabled in "
                "the kernel cmdline. Reboot the server and re-run "
                "the wizard to continue from where we left off."
            )
            QMessageBox.information(
                self, "Reboot Required",
                f"IOMMU has been enabled on {self._server_url}.\n\n"
                f"Reboot the server, then re-run the Quick Start "
                f"Wizard — already-completed steps will be skipped.",
            )
            self.wizard().setProperty("done_text", (
                "IOMMU is turned on, but the server must reboot before it "
                "works."))
            self._done = True
            self.completeChanged.emit()
            return
        self._step_idx += 1
        self._advance()

    def _wait_for_install(self) -> None:
        """Ask every 5 s how the install goes, until it has ended."""
        self._install_errors = self._install_no_result = 0
        self._install_timer = QTimer(self)
        self._install_timer.setInterval(5000)
        self._install_timer.timeout.connect(self._ask_install)
        self._install_timer.start()
        self._cancel_btn.begin()
        self._detail.setText(
            "<b>Installing DPDK and building tx_worker.</b> This takes 5 to "
            "10 minutes on a fresh server."
        )

    def _stop(self, *_result) -> None:
        """Back or closed: nothing more may run or open a window."""
        self._stop_waiting()
        _forget(self._workers)

    def _stop_waiting(self) -> None:
        timer = getattr(self, "_install_timer", None)
        if timer is not None:
            timer.stop()
        self._install_timer = None
        self._cancel_btn.over()

    def _on_cancel_says(self, text: str, kind: str) -> None:
        self._detail.setText(colored(kind, html.escape(text), self))

    def _ask_install(self) -> None:
        Worker = _api_worker()
        w = Worker(
            method="GET",
            url=f"{self._server_url}/api/admin/install_dpdk/log",
            timeout=10,
        )
        w.done.connect(self._on_install_answer)
        self._workers.append(w)
        w.start()

    def _on_install_answer(self, data, err) -> None:
        if getattr(self, "_install_timer", None) is None:
            return      # an answer that came after the end
        error = install_error(data, err)
        if error:
            self._install_errors += 1
            if self._install_errors >= 3:
                self._stop_waiting()
                self._step_failed(error, (
                    f"The server does not answer any more: {error}\nThe "
                    f"install may still be running there."))
            return
        self._install_errors = 0
        phase = data.get("phase") or {}
        if phase.get("overall_pct") is not None:
            self._detail.setText(
                f"<b>Installing DPDK and building tx_worker.</b> "
                f"{html.escape(str(phase.get('step_name') or ''))} "
                f"About {phase['overall_pct']}% done."
            )
        cancels = self._cancel_btn.look(data)
        if cancels:
            self._on_cancel_says(cancels, "note")
        if data.get("running"):
            return
        if data.get("cancelled"):
            self._stop_waiting()
            self._set_row(self._step_idx, "skip", "cancelled")
            self._on_cancel_says(
                "Cancelled. The steps after it did not run either. What is there by now "
                "stays: Run again goes on with it.", "note")
            self._go_on_btn.setText("Run again")
            self._go_on_btn.show()
            return
        code = data.get("return_code")
        if code is None:
            # Just ended, or the server restarted and does not know.
            self._install_no_result += 1
            if self._install_no_result < 3:
                return
        self._stop_waiting()
        if code == 0 or code == INSTALL_NEEDS_REBOOT:
            self._step_ok()
            self._step_idx += 1
            self._advance()
        elif code is None:
            self._step_failed("the result of the install is not known", (
                "The server does not know how the install ended; it may "
                "have restarted. Cancel and start the wizard again to see "
                "what is installed."))
        else:
            last = "\n".join((data.get("log") or "").splitlines()[-10:])
            reason = install_reason(data.get("log"))
            self._step_failed(reason or f"install_dpdk.sh exit {code}", (
                f"{reason or f'The install ended with error {code}.'} "
                f"Log on the server: "
                f"{data.get('log_path') or 'not known'}\n{last}"))

    def _run_bind(self):
        if self._picked is not None:
            # Picked before, and the steps it needed are done now.
            self._bind_card(card_name(self._picked), self._picked)
            return
        Worker = _api_worker()
        w = Worker(
            method="GET",
            url=f"{self._server_url}/api/dpdk/interfaces",
            timeout=15,
        )
        w.done.connect(self._on_interfaces_for_bind)
        self._workers.append(w)
        w.start()

    def _on_interfaces_for_bind(self, data, err):
        error = answer_error(data, err)
        if error:
            self._step_failed(error, f"The cards of the server could not be "
                                     f"listed: {error}")
            return
        interfaces = data.get("interfaces") or []
        if not interfaces:
            self._step_failed("no interfaces reported",
                              "The server found no network cards.")
            return

        # v0.3.11: chain a bind-history fetch so bound NICs in the
        # picker show their pre-bind name. Same pattern as
        # MakeDpdkReadyDialog. Non-fatal on failure.
        Worker = _api_worker()
        w = Worker(
            method="GET",
            url=f"{self._server_url}/api/admin/bind_history",
            timeout=5,
        )
        w.done.connect(
            lambda hist_data, hist_err, ifaces=interfaces:
                self._on_history_for_bind(ifaces, hist_data, hist_err)
        )
        self._workers.append(w)
        w.start()

    def _on_history_for_bind(self, interfaces, hist_data, hist_err):
        """History fetch returned — merge and continue to picker."""
        if hist_err:
            logger.debug(
                f"[WIZARD] bind_history fetch failed (non-fatal): "
                f"{hist_err}"
            )
            history = {}
        else:
            history = (hist_data or {}).get("history") or {}
        meta = choose_card(
            self, augment_with_bind_history(interfaces, history),
            management_iface=self._mgmt_iface,
            selected=self._selected_iface)
        if meta is None:
            self._set_row(self._step_idx, "skip", "cancelled")
            self._on_all_done()
            return
        chosen = card_name(meta)
        never = why_not_usable(meta, self._mgmt_iface)
        if never:
            self._step_failed(f"{chosen} can't be used",
                              f"{chosen} can't be used: {never}. Choose "
                              f"another card.")
            return
        if card_needs_vfio(meta) and missing_for_vfio_cards(self._status):
            # Such a card can't send yet. Its steps change how the server
            # boots, so they are shown first and wait for a click.
            missing = ", ".join(missing_for_vfio_cards(self._status))
            self._picked = meta
            self._fill(plan(self._status, card=meta))
            self._detail.setText(
                f"<b>{html.escape(chosen)} needs more before DPDK can use "
                f"it: {missing}.</b><br/>These steps were added to the list. "
                f"IOMMU needs a reboot of the server. Click <b>Run "
                f"these steps</b> to go on, or Cancel to leave the server as it is."
            )
            self._go_on_btn.setText("Run these steps")
            self._go_on_btn.show()
            return
        self._bind_card(chosen, meta)

    def _bind_card(self, chosen: str, meta: dict) -> None:
        """Bind the chosen card, or note why it needs no bind."""
        kind = classify_iface_driver(meta)
        if kind not in ("bifurcated", "bound") and not ask_to_bind(
                self, meta, "Tools → DPDK → Advanced → Unbind Interface"):
            self._picked = None
            self._set_row(self._step_idx, "skip", "not bound")
            self._on_all_done()
            return
        self._bound_iface = chosen
        self._used_card = meta
        action = self._actions[self._step_idx]
        action.body["interface"] = chosen
        if re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]",
                        str(meta.get("pci") or "")):
            action.body["pci"] = meta["pci"]

        # v0.3.11: bifurcated NICs (Mellanox mlx4/mlx5) skip the
        # vfio-pci bind — DPDK uses them via RDMA verbs alongside
        # the kernel driver. Mark the step ok and continue. A card that
        # is bound already needs none either.
        if kind in ("bifurcated", "bound"):
            self._step_ok(f"{chosen} — " + (
                "needs no bind" if kind == "bifurcated"
                else "bound already"))
            self._step_idx += 1
            self._advance()
            return

        self._send_bind()

    def _send_bind(self, **more):
        """``more``: force=True after the user was asked."""
        Worker = _api_worker()
        w = Worker(
            method="POST",
            url=f"{self._server_url}/api/dpdk/bind",
            json={**self._actions[self._step_idx].body, **more},
            timeout=60,
        )
        w.done.connect(
            lambda data, err: self._on_bind_done(data, err, **more))
        self._workers.append(w)
        w.start()

    def _on_bind_done(self, data, err, force=False):
        if not force and ask_to_go_on(self, self._bound_iface, data):
            self._send_bind(force=True)
            return
        # The next try asks for the card again.
        self._picked = None
        error = answer_error(data, err)
        if error:
            name, self._bound_iface = self._bound_iface, None
            self._used_card = None
            self._step_failed(f"{name} was not bound",
                              f"{name} was not bound. {error}")
            return
        self._used_card = {**(self._used_card or {}),
                           "name": self._bound_iface, "driver": "vfio-pci"}
        if data.get("warning"):
            self._notes.append(data["warning"])
        self._step_ok(f"bound {self._bound_iface}")
        self._step_idx += 1
        self._advance()

    def _on_all_done(self):
        """All steps ran. Ask the server once more: "ready" must be true
        for the card that was chosen, also when steps were unchecked."""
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

    def _on_final_status(self, data, err):
        error = status_error(data, err)
        name = html.escape(self._bound_iface or "")
        if error:
            text = colored("bad", f"All steps completed, but the server "
                                  f"could not be checked again: "
                                  f"{html.escape(error)}", self)
        elif not self._used_card:
            missing = ", ".join(missing_parts(
                data, self.wizard().property("cards") or [],
                management_iface=self._mgmt_iface))
            text = ("No card was made ready. " + html.escape(
                f"DPDK is not ready. Still missing: {missing}. "
                f"{reboot_note(data)}" if missing
                else "DPDK itself is complete on this server."))
        elif not is_dpdk_ready(data, card=self._used_card):
            missing = ", ".join(missing_parts(data, card=self._used_card))
            text = (colored("bad", f"<b>DPDK is not ready on "
                                   f"<code>{name}</code>.</b>", self)
                    + f" Still missing: {html.escape(missing)}. "
                    f"{html.escape(reboot_note(data))}")
        else:
            text = (colored("ok", "<b>✓ DPDK is ready.</b>", self)
                    + f" Card: <code>{name}</code>. " + (
                        "It is bound to vfio-pci."
                        if card_needs_vfio(self._used_card)
                        else "It stays with its Linux driver."))
            self.wizard().setProperty("bound_iface", self._bound_iface)
        text += "".join("<br>" + colored("warn", html.escape(note), self)
                        for note in self._notes)
        self.wizard().setProperty("done_text", text)
        self._detail.setText(f"{text}{'<br>' if self._notes else ' '}Click <b>Next</b> for the summary.")
        self._done = True
        self.completeChanged.emit()


class _DonePage(QWizardPage):
    """Page 5 — summary + next-step nudges."""

    def __init__(self):
        super().__init__()
        self.setTitle("Done")
        self.setFinalPage(True)
        v = QVBoxLayout(self)
        self._summary = QLabel("")
        self._summary.setWordWrap(True)
        v.addWidget(self._summary)

    def initializePage(self):
        bound = self.wizard().property("bound_iface")
        text = self.wizard().property("done_text") or ""
        if bound:
            self._summary.setText(
                f"<p>{text}</p>"
                f"<p>To start sending traffic, you can either:</p>"
                f"<ul>"
                f"<li>Open the Streams tab, add a stream on this NIC, "
                f"choose <i>Send with: DPDK</i> on its Engine tab, and click ▶ Start.</li>"
                f"<li>Or use <b>Tools → DPDK → Blast a Flow…</b> for "
                f"a one-click test flow of 1500-byte UDP packets at line rate.</li>"
                f"</ul>"
                f"<p>Click <b>Finish</b> to close the wizard.</p>"
            )
        else:
            self._summary.setText(
                f"<p>{text}</p>"
                "<p>The wizard ended without a card that is ready. You can "
                "re-run it any time from <b>Tools → DPDK → Advanced → "
                "Quick Start Wizard…</b>. Already-completed steps "
                "will be skipped automatically.</p>"
            )


# ─────────────────────────────────── wizard


class DpdkQuickStartWizard(QWizard):
    """Top-level QWizard. Pages registered in order; the wizard
    handles Next/Back/Finish chrome on its own."""

    def __init__(
        self,
        server_url: str,
        *,
        management_iface: Optional[str] = None,
        selected_iface: Optional[str] = None,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("DPDK Quick Start Wizard")
        self.setWizardStyle(QWizard.ModernStyle)
        self.setOption(QWizard.NoBackButtonOnStartPage, True)
        self.setOption(QWizard.HaveHelpButton, False)
        self.setMinimumWidth(720)
        self.resize(760, 580)
        # v0.3.11: application-modal so the main window is blocked
        # while the wizard runs. Default QWidget modality on
        # macOS doesn't reliably block the parent for QWizard;
        # explicit ApplicationModal is portable.
        self.setWindowModality(Qt.ApplicationModal)

        self.addPage(_WelcomePage(server_url))
        survey_page = _SurveyPage(server_url, management_iface)
        self.addPage(survey_page)
        self.finished.connect(survey_page._stop)
        self.addPage(_PlanPage(server_url, management_iface))
        run_page = _RunPage(server_url, management_iface, selected_iface)
        self.addPage(run_page)
        self.finished.connect(run_page._stop)
        self.addPage(_DonePage())
