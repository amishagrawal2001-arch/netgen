"""The MTU of a port, from its right-click menu. A stream with larger frames is
not sent, and the client only said "choose a larger MTU"."""
from PyQt5.QtWidgets import QInputDialog, QMessageBox

from utils.server_errors import response_reason

LEAST, MOST = 68, 65535     # what a port really takes, the server says


def _entry(window, address, port):
    """What the client knows about this port, or {}"""
    for server in getattr(window, "server_interfaces", None) or []:
        if server.get("address") == address:
            return next((one for one in server.get("interfaces") or []
                         if isinstance(one, dict) and one.get("name") == port), {})
    return {}


def menu_text(window, address, port):
    now = _entry(window, address, port).get("mtu")
    return f"MTU ({now})…" if now else "MTU…"


def change(window, address, port):
    """Ask for the MTU and set it."""
    entry = _entry(window, address, port)
    mtu, ok = QInputDialog.getInt(
        window, f"MTU of {port}",
        f"The largest packet that {port} sends, without its Ethernet header.\n"
        "1500 is usual, 9000 is for jumbo frames. The ports on the way have to\n"
        "take them too. The link can go down for a moment, and the server\n"
        "keeps the value until it restarts.",
        int(entry.get("mtu") or 1500), LEAST, MOST)
    if not ok or mtu == entry.get("mtu"):
        return
    url = address.rstrip("/") if "://" in address else f"http://{address.rstrip('/')}"
    try:
        answer = window._post_off_window(f"{url}/api/interfaces/{port}/mtu", {"mtu": mtu}, timeout=20)
    except Exception as error:
        QMessageBox.warning(window, "MTU not changed", f"Could not reach {address}: {error}")
        return
    if answer.status_code == 404:
        why = f"{address} runs an older netgen that can't set the MTU of a port. Upgrade it first."
    elif not answer.ok:
        why = response_reason(answer)
    else:
        entry["mtu"] = mtu
        window.statusBar().showMessage(f"{port} on {address} has an MTU of {mtu} now.", 8000)
        return
    QMessageBox.warning(window, "MTU not changed", why)
