"""Help → License Status… dialog — read-only view of the currently
loaded license plus a Deactivate button.

Activation itself happens in the blocking
`widgets.license_activation_dialog.LicenseActivationDialog` at
startup (v0.5.183). This dialog is post-activation only: it shows
the operator what license they're running under and lets them
remove it (which forces re-activation on next launch)."""
from __future__ import annotations

from typing import Optional

import os as _os

from PyQt5.QtCore import Qt, QUrl
from PyQt5.QtGui import QDesktopServices, QFont
from PyQt5.QtWidgets import (
    QDialog, QDialogButtonBox, QLabel, QMessageBox,
    QPushButton, QVBoxLayout, QWidget,
)

_BUY_URL = _os.environ.get(
    "NETGEN_LICENSE_BUY_URL",
    "https://www.tyllink.net/products/tyllink-netgen",
)

from utils.license import (
    SOLD_SEPARATELY, License, load as load_license,
    machine_fingerprint, remove as remove_license,
)
from utils.wide_form import WideForm


class LicenseDialog(QDialog):
    """Read-only status dialog with Activate/Renew/Deactivate
    actions. v0.5.184: added inline Activate so a trial-mode
    operator can upgrade to a paid JWT without waiting for the trial
    to expire (previously the activation flow was only reachable at
    startup, which meant `~/.netgen/trial.json` present → no path to
    paste a paid key)."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Netgen License")
        self.setMinimumWidth(560)
        self._license: License = load_license()
        self._build_ui()
        self._refresh()
        # A width that is set by hand counts more than what the rows need:
        # the end of the fingerprint was cut off.
        self.setMinimumWidth(max(560, self.sizeHint().width()))

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 14, 18, 14)
        outer.setSpacing(10)

        self._status_label = QLabel()
        self._status_label.setWordWrap(True)
        self._status_label.setTextInteractionFlags(
            Qt.TextSelectableByMouse)
        outer.addWidget(self._status_label)

        details = WideForm()
        details.setSpacing(6)
        self._email_val = QLabel("—")
        self._type_val = QLabel("—")
        self._billing_val = QLabel("—")
        self._start_val = QLabel("—")
        self._end_val = QLabel("—")
        self._session_val = QLabel("—")
        self._fp_val = QLabel("—")
        mono = QFont()
        mono.setStyleHint(QFont.Monospace)
        mono.setFamily("Menlo")
        for v in (self._email_val, self._type_val,
                  self._billing_val, self._start_val,
                  self._end_val, self._session_val, self._fp_val):
            v.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._fp_val.setFont(mono)
        details.addRow("Email:", self._email_val)
        details.addRow("License type:", self._type_val)
        details.addRow("Billing:", self._billing_val)
        details.addRow("Starts:", self._start_val)
        details.addRow("Entitlement ends:", self._end_val)
        details.addRow("Session expires:", self._session_val)
        details.addRow("Device fingerprint:", self._fp_val)
        outer.addLayout(details)

        self._features_label = QLabel()
        self._features_label.setStyleSheet(
            "color: #475569; font-size: 12px;")
        self._features_label.setWordWrap(True)
        outer.addWidget(self._features_label)

        buttons = QDialogButtonBox()
        # v0.5.184: Activate — reachable from trial/paid/no-license
        # so the operator can paste a fresh JWT any time (trial
        # upgrade, mid-cycle key rotation, or just to load a new
        # end_date). Reuses the same LicenseActivationDialog the
        # boot gate uses; cancel closes without side effects.
        self._activate_btn = QPushButton("Activate License…")
        self._activate_btn.clicked.connect(self._on_activate)
        buttons.addButton(self._activate_btn,
                          QDialogButtonBox.ActionRole)
        # v0.5.183: Renew — open the buy URL. Shown always but
        # highlighted amber when license is ≤30 days or in-grace.
        self._renew_btn = QPushButton("Renew License…")
        self._renew_btn.clicked.connect(self._on_renew)
        buttons.addButton(self._renew_btn,
                          QDialogButtonBox.ActionRole)
        self._deactivate_btn = QPushButton("Deactivate")
        self._deactivate_btn.clicked.connect(self._on_deactivate)
        buttons.addButton(self._deactivate_btn,
                          QDialogButtonBox.DestructiveRole)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        buttons.addButton(close_btn, QDialogButtonBox.RejectRole)
        outer.addWidget(buttons)

    def _refresh(self) -> None:
        lic = self._license
        renew_urgent = False
        if lic.is_valid:
            days = lic.days_until_expiry()
            if lic.in_grace_period():
                self._status_label.setText(
                    f"<b style='color:#b91c1c;'>Grace period — "
                    f"{lic.notes[0] if lic.notes else 'renew now'}</b>")
                renew_urgent = True
            elif days is not None and days < 30:
                self._status_label.setText(
                    f"<b style='color:#b45309;'>License active — "
                    f"expires in {days} day(s).</b>")
                renew_urgent = True
            else:
                self._status_label.setText(
                    "<b style='color:#047857;'>License active.</b>")
        elif lic.reason == "no license":
            self._status_label.setText(
                "<b style='color:#b91c1c;'>No license loaded.</b> "
                "Choose Activate License… to sign in or enter one.")
        else:
            self._status_label.setText(
                f"<b style='color:#b91c1c;'>License problem: "
                f"{lic.reason}.</b>")
            renew_urgent = True
        # v0.5.183: highlight Renew when the operator is close to
        # (or past) expiry so the CTA stands out.
        if renew_urgent:
            self._renew_btn.setStyleSheet(
                "QPushButton {"
                "  background: #1e40af; color: white;"
                "  padding: 6px 14px; font-weight: 600;"
                "  border: none; border-radius: 4px;"
                "}"
                "QPushButton:hover { background: #1e3a8a; }"
            )
        else:
            self._renew_btn.setStyleSheet("")

        self._email_val.setText(lic.email or "—")
        self._type_val.setText(lic.license_type or "—")
        self._billing_val.setText(lic.billing_type or "—")
        self._start_val.setText(
            lic.start_date.isoformat() if lic.start_date else "—")
        self._end_val.setText(
            lic.end_date.isoformat() if lic.end_date else "—")
        self._session_val.setText(
            lic.expiry.isoformat(timespec="minutes")
            if lic.expiry else "—")
        # Show local device fingerprint. Copy-able so the operator
        # can paste it into the license-server admin UI when they
        # need to issue a device-bound offline code.
        self._fp_val.setText(machine_fingerprint())

        # Signed in online (like NexTerm)? Deactivate becomes Sign out.
        from utils import license_online as _online
        self._online = _online.has_session()
        self._deactivate_btn.setText("Sign out" if self._online else "Deactivate")
        self._deactivate_btn.setEnabled(self._online or bool(lic.jwt_token))
        if self._online and lic.email:
            self._email_val.setText(f"{lic.email} (signed in)")

        missing = [SOLD_SEPARATELY[one] for one in lic.left_out()] if lic.is_valid else []
        names = [name for name in (*SOLD_SEPARATELY.values(), "RDMA Blast", "RDMA Topology", "RFC 2544")
                 if name not in missing]
        self._features_label.setText(
            f"{'Unlocked' if lic.is_valid else 'Locked'} features: {', '.join(names)}."
            + (f"<br><b>Not in this license:</b> {' and '.join(missing)}." if missing else ""))
        # v0.5.184: when running under a trial, promote Activate to
        # the primary CTA so the operator sees "here's where I paste
        # my paid key" without hunting. Also highlight it if we're
        # in-grace or invalid so recovery is one click away.
        activate_urgent = (
            lic.is_trial() or lic.in_grace_period() or not lic.is_valid
        )
        if activate_urgent:
            self._activate_btn.setStyleSheet(
                "QPushButton {"
                "  background: #1e40af; color: white;"
                "  padding: 6px 14px; font-weight: 600;"
                "  border: none; border-radius: 4px;"
                "}"
                "QPushButton:hover { background: #1e3a8a; }"
            )
            if lic.is_trial():
                self._activate_btn.setToolTip(
                    "You're on a trial. Click to paste a paid "
                    "license JWT and switch over immediately.")
            elif lic.in_grace_period():
                self._activate_btn.setToolTip(
                    "License expired — running under grace period. "
                    "Paste a renewed license to clear the warning.")
            else:
                self._activate_btn.setToolTip(
                    "Paste a license JWT to activate this device.")
        else:
            self._activate_btn.setStyleSheet("")
            self._activate_btn.setToolTip(
                "Paste a different license JWT (e.g. after key "
                "rotation or renewal).")

    def _on_activate(self) -> None:
        """Open the same LicenseActivationDialog used at boot.
        v0.5.184: primary path for trial → paid upgrade without
        waiting for the trial to expire."""
        from widgets.license_activation_dialog import (
            LicenseActivationDialog,
        )
        dlg = LicenseActivationDialog(self)
        if dlg.exec_() == QDialog.Accepted:
            # Re-read from disk (JWT wins over trial in load()).
            self._license = load_license()
            self._refresh()

    def _on_renew(self) -> None:
        """Open the buy URL in the default browser."""
        QDesktopServices.openUrl(QUrl(_BUY_URL))

    def _on_deactivate(self) -> None:
        from utils import license_online as _online
        if _online.has_session():
            confirm = QMessageBox.question(
                self, "Sign out",
                "Sign out of NetGen on this computer? Its seat is freed "
                "for another computer, and you'll sign in again next launch.",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if confirm != QMessageBox.Yes:
                return
            note = _online.sign_out()
            if note:
                QMessageBox.information(self, "Signed out", note)
            self._license = load_license()
            self._refresh()
            return
        if not self._license.jwt_token:
            return
        confirm = QMessageBox.question(
            self, "Deactivate license",
            "Remove the saved license? You'll need to re-activate "
            "on next launch.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return
        try:
            remove_license()
        except OSError as exc:
            QMessageBox.warning(
                self, "Could not deactivate", str(exc))
            return
        self._license = load_license()
        self._refresh()


def show_license_dialog(parent: Optional[QWidget] = None) -> None:
    dlg = LicenseDialog(parent)
    dlg.exec_()
