"""What the rows of icons below the tables of the Devices tab share: the same
actions on a right-click, the device that Add is for, and a fresh status."""
import logging

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QIcon, QKeySequence, QPainter
from PyQt5.QtWidgets import QInputDialog, QMenu, QMessageBox, QShortcut

from utils.devices_tab_background import in_background, side_by_side, tell
from utils.server_errors import request_error_reason, response_reason

logger = logging.getLogger(__name__)


def menu_icon(menu, icon) -> QIcon:
    """`icon` in the colour of the menu's text: black can't be seen in dark mode."""
    picture = icon.pixmap(64, 64)
    if picture.isNull():
        return icon
    painter = QPainter(picture)
    painter.setCompositionMode(QPainter.CompositionMode_SourceIn)
    painter.fillRect(picture.rect(), menu.palette().windowText())
    painter.end()
    return QIcon(picture)


def menu_text(button):
    """What a button is called in a menu: its text, or how its tooltip begins."""
    text = button.text().strip() or button.toolTip()
    for more in (" (", ": ", " — "):
        text = text.split(more)[0]
    return text


def add_button(menu, button, text="", enabled=True):
    """The same as a click on `button`, in `menu`."""
    action = menu.addAction(menu_icon(menu, button.icon()), text or menu_text(button), button.click)
    action.setToolTip(button.toolTip())
    action.setEnabled(enabled and button.isEnabled())
    return action


def same_on_right_click(table, *buttons):
    """A right-click on `table` offers what the icons below it do. None: a line.
    The row under the mouse is selected, unless it is one of several that are."""
    def shown(place):
        row = table.rowAt(place.y())
        if row >= 0 and row not in {index.row() for index in table.selectedIndexes()}:
            table.selectRow(row)
        menu = QMenu(table)
        menu.setToolTipsVisible(True)
        for button in buttons:
            menu.addSeparator() if button is None else add_button(menu, button)
        menu.exec_(table.viewport().mapToGlobal(place))
        menu.deleteLater()

    table.setContextMenuPolicy(Qt.CustomContextMenu)
    table.customContextMenuRequested.connect(shown)


def delete_key(table, delete):
    """The Delete key, when `table` has the focus and not one of its editors."""
    key = QShortcut(QKeySequence(Qt.Key_Delete), table)
    key.setContext(Qt.WidgetShortcut)
    key.activated.connect(delete)


def row_to_add_to(tab, protocol):
    """The row in the Devices table that gets `protocol`: the one selected
    there, else the user picks one. None: nothing to add to, or Cancel."""
    table = tab.devices_table
    selected = table.selectedItems()
    if selected:
        return selected[0].row()
    rows = [row for row in range(table.rowCount()) if not table.isRowHidden(row)]
    if not rows:
        QMessageBox.information(tab, f"Add {protocol}",
                                f"There is no device yet. Add one in the Devices tab, then {protocol} here.")
        return None
    devices = [tab._device_of_row(row) or {} for row in rows]
    has = [protocol.replace("-", "") in (device.get("protocols") or []) for device in devices]
    names = [", ".join(filter(None, (table.item(row, tab.COL["Device Name"]).text(), device.get("Interface"))))
             + (f" (has {protocol})" if its else "") for row, device, its in zip(rows, devices, has)]
    names = [name if names.count(name) == 1 else f"{name}, row {row + 1}" for row, name in zip(rows, names)]
    name, chosen = QInputDialog.getItem(tab, f"Add {protocol}", f"Add {protocol} to this device:", names,
                                        has.index(False) if False in has else 0, False)
    return rows[names.index(name)] if chosen else None


def server_names(tab):
    """{address: "TG 0"}"""
    return {server.get("address"): f"TG {server.get('tg_id', '0')}"
            for server in getattr(tab.main_window, "server_interfaces", None) or []}


def fresh_status(tab, protocol, table, draw, button=None, of_device=""):
    """Each server that has a device in `table` (in its selected rows, if there
    are any) looks at `protocol` now, not at its next turn, then draw(). Two
    servers: each knows its own devices only.

    `button`: the icon that was clicked, its user is told how it went.
    `of_device`: an address that looks at one device only, for selected rows."""
    import requests
    key, selected = protocol.replace("-", "").lower(), {index.row() for index in table.selectedIndexes()}
    of_server = {}
    for row in sorted(selected) or range(table.rowCount()):
        device = tab._device_of_row(row, table)
        server = tab._server_of(device) if isinstance(device, dict) else None
        if server:
            of_server.setdefault(server, {})[device.get("device_id")] = device
    of_server = of_server or dict.fromkeys(tab.get_server_urls(), {})

    def ask(item):
        """In a thread: why this server did not look, or ""."""
        server, devices = item
        asks = [lambda: requests.post(f"{server}/api/{key}/monitor/force-check", timeout=15)]
        if of_device and selected and devices and all(devices):
            asks = [lambda one=one: requests.get(f"{server}{of_device}/{one}", timeout=10) for one in devices]
        problem = ""
        for one in asks:
            try:
                answer = one()
                problem = problem or ("" if answer.status_code == 200 else response_reason(answer))
            except Exception as exc:  # noqa: BLE001
                return request_error_reason(exc)            # the next one would wait as long
        return problem

    def checked(answers, _error):
        tab.device_db_snapshot.refresh_after_write(key, draw)
        names = server_names(tab)
        problems = [f"{names.get(server, server)}: {problem}"
                    for server, problem in zip(of_server, answers or []) if problem]
        if problems:
            logger.warning(f"[{protocol} REFRESH] no fresh status: {problems}")
        if button is None:
            return
        button.setEnabled(True)
        count = sum(map(len, of_server.values()))
        if problems:
            tell(tab, f"No fresh {protocol} status from {'; '.join(problems)}. "
                      f"The table shows the last known state.", 15000)
        elif count:
            tell(tab, f"{protocol} status of {count} device{'' if count == 1 else 's'} checked.")
        else:
            tell(tab, f"No device in this table has {protocol}.")

    if not of_server:
        if button is not None:
            tell(tab, f"No server to ask for the {protocol} status. Select one on the left.")
        return
    if button is not None:
        button.setEnabled(False)
    in_background(tab, lambda: side_by_side(ask, list(of_server.items())), checked,
                  doing=f"Checking {protocol}…" if button is not None else "")
