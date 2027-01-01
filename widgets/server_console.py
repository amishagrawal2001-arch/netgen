"""Opens the console of a server, its page /admin, in the browser. The page
needs no login token, and when the server does not answer the browser says so."""
from PyQt5.QtCore import Qt, QUrl
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import QMessageBox

TITLE = "Open Server Console"


def console_url(address: str) -> str:
    address = address.strip().rstrip("/")
    return f"{address if '://' in address else f'http://{address}'}/admin"


def open_console(parent, address: str) -> bool:
    url = console_url(address)
    if QDesktopServices.openUrl(QUrl(url)):
        return True
    box = QMessageBox(QMessageBox.Warning, TITLE,
                      f"No browser could be opened. This is the address of the console:\n\n{url}",
                      QMessageBox.Ok, parent)
    box.setTextInteractionFlags(Qt.TextSelectableByMouse)   # to copy it
    box.exec_()
    return False
