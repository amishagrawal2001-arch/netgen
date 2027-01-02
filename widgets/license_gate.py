"""DPDK and Netgen AI can be sold separately. What a license leaves out is not
grey, which would not say why: it says so when it is chosen."""
from typing import Dict, List

from PyQt5.QtCore import QThread, QUrl
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import QMessageBox

from utils import license as licenses
from utils.license import AI, DPDK, NAMES, why_locked  # noqa: F401 - AI, DPDK: for those who ask
from utils.wait_for_worker import run_and_wait


class _CheckIn(QThread):
    """Asks the license server what the license includes now."""
    said = ("", "")

    def run(self):
        from utils import license_online
        try:
            self.said = license_online.heartbeat()
        except Exception as exc:  # noqa: BLE001 - it is said, and nothing else changes
            self.said = ("offline", f"The license server could not be asked: {exc}")


def may_use(window, feature: str, about: str = "") -> bool:
    """Whether the license includes this, one of NAMES. If not, a message says why and
    what to do about it. about: what does not happen without it."""
    from utils import license_online
    told = ""
    while True:
        why = why_locked(feature)
        if not why:
            return True
        name, signed_in = NAMES[feature], license_online.has_session()
        box = QMessageBox(QMessageBox.Information, f"{name}: Not in Your License", why, parent=window)
        box.setInformativeText("\n\n".join(filter(None, (
            about, told,
            "Sign in, or paste a license key, in License Status." if not licenses.load().is_valid else
            f"To get {name}, add it to your license. Check Again then asks the license server." if signed_in else
            f"To get {name}, add it to your license. Then sign in, or paste the new license key, in License Status."))))
        again = box.addButton("Check Again", QMessageBox.ActionRole) if signed_in else None
        status = box.addButton("License Status…", QMessageBox.ActionRole)
        buy = box.addButton("Buy…", QMessageBox.ActionRole)
        box.setDefaultButton(box.addButton(QMessageBox.Close))
        box.exec_()
        clicked = box.clickedButton()
        box.deleteLater()
        if clicked is buy:
            from widgets.license_dialog import _BUY_URL
            QDesktopServices.openUrl(QUrl(_BUY_URL))
            return False
        if again is not None and clicked is again:
            worker = _CheckIn()
            run_and_wait(worker)
            told = worker.said[1]
            if worker.said[0] == "ok" and why_locked(feature) == why:
                told = "The license server was asked just now, and it is still not included."
        elif clicked is status:
            show = getattr(window, "show_license_dialog", None)
            if show is None:
                from widgets.license_dialog import show_license_dialog
                show_license_dialog(window)
            else:
                show()
            told = ""
        else:
            return False


def lacking(stream: dict, mine: licenses.License) -> str:
    """What this stream uses, DPDK or RDMA, and my license does not include, or "" """
    return next((one for one in licenses.needed_by(stream) if why_locked(one, mine)), "")


NOT_STARTED = "With Scapy as the engine they can be started: Edit Stream, tab Engine, Send with and Count with."


def not_started(window, left_out: Dict[str, List[str]]) -> None:
    """The names of the streams that were not started, by what they lack."""
    for feature, names in left_out.items():
        may_use(window, feature, f"These streams were not started, because they use {NAMES[feature]}:\n"
                + "\n".join(names) + (f"\n\n{NOT_STARTED}" if feature == DPDK else ""))
