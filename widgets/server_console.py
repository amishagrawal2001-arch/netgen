"""Opens the console of a server, its page /admin, in the browser. The page
needs no login token, and when the server does not answer the browser says so."""
from PyQt5.QtCore import Qt, QUrl
from PyQt5.QtGui import QDesktopServices, QIcon, QPainter, QPixmap
from PyQt5.QtWidgets import QMessageBox

from utils.qicon_loader import r_icon

TITLE = "Open Server Console"


def console_url(address: str) -> str:
    address = address.strip().rstrip("/")
    return f"{address if '://' in address else f'http://{address}'}/admin"


def menu_icon(menu) -> QIcon:
    """In the colour of the menu's text: black can't be seen in dark mode."""
    picture = QPixmap(r_icon("icons/console.png"))
    painter = QPainter(picture)
    painter.setCompositionMode(QPainter.CompositionMode_SourceIn)
    painter.fillRect(picture.rect(), menu.palette().windowText())
    painter.end()
    return QIcon(picture)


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
