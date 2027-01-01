"""Which device a row of a table is about (used by widgets/devices_tab.py and
the devices_tab_*.py of the protocols).

Two servers can have a device of the same name. So the first cell of a row has
the id of its device in Qt.UserRole; the name is only used without an id.
"""
import functools

from PyQt5.QtCore import QItemSelectionModel, Qt
from PyQt5.QtWidgets import QMessageBox, QTableWidgetItem


def device_cell(device, text=None):
    """The first cell of a row of this device: its name, or `text`."""
    item = QTableWidgetItem(device.get("Device Name", "") if text is None else text)
    item.setData(Qt.UserRole, device.get("device_id"))
    return item


PARTLY_UP = "Partly up"


def neighbors_in_one_row(neighbors, up, name):
    """OSPF and IS-IS have one row for all neighbors of a device. It showed the
    first one only: a stuck neighbor hid one that worked, and the other way
    round. ``up(neighbor)``: does it work, ``name(neighbor)``: what to call it.

    Returns (the neighbor for the other columns, "Up", "Down" or PARTLY_UP,
    their names, their states, the tooltip)."""
    neighbors = sorted(neighbors, key=lambda n: not up(n))
    good = sum(map(up, neighbors))
    status = "Up" if good == len(neighbors) else PARTLY_UP if good else "Down"
    lines = [f"{name(n)}: {n.get('state') or 'Unknown'}" + (
        f" on {n['interface']}" if n.get("interface") else "") for n in neighbors]
    tip = "" if len(neighbors) == 1 else "\n".join(
        [f"{good} of {len(neighbors)} neighbors are up", *lines])
    return (neighbors[0], status, ", ".join(dict.fromkeys(map(name, neighbors))),
            ", ".join(n.get("state") or "Unknown" for n in neighbors), tip)


def device_key(table, row, column=0):
    """The id of the device in this row, or its name when it has none."""
    item = table.item(row, column)
    if item is None:
        return None
    device = item.data(Qt.UserRole)
    if isinstance(device, dict):            # DHCP and VXLAN keep more there
        device = device.get("device_id") or device.get("device_name")
    return device or item.text().strip()


def rows_or_all(tab, table, protocol):
    """Attach and Detach Route Pools are for the selected rows, or for all that
    are shown when none is. The dialog names them. False: there is no row."""
    if not table.selectedItems():
        for row in range(table.rowCount()):
            if not table.isRowHidden(row):
                table.selectionModel().select(
                    table.model().index(row, 0),
                    QItemSelectionModel.Select | QItemSelectionModel.Rows)
    if table.selectedItems():
        return True
    QMessageBox.warning(tab, "Route Pools",
                        f"No device in this table has {protocol}. Add {protocol} to one first.")
    return False


def keeps_view(key):
    """For a method that draws the protocol table `key`: the same rows stay
    selected. Without a selection, Apply would mean every device."""
    def decorate(draw):
        @functools.wraps(draw)
        def draw_and_keep(self, *args, **kwargs):
            from utils import device_db_snapshot as snapshot    # it imports device_key
            name, cols = snapshot._TABLE_FOR_KEY[key]
            table = getattr(self.parent, name, None)
            view = snapshot._capture_view(table, cols)
            try:
                return draw(self, *args, **kwargs)
            finally:
                snapshot._restore_view(table, view, cols)
        return draw_and_keep
    return decorate


def select_again(table, device, column, text):
    """After a dialog changed the text of the selected row, the row is found by
    its device and one cell that is as before."""
    if table.selectedIndexes():
        return
    key = device.get("device_id") or device.get("Device Name")
    for row in range(table.rowCount()):
        cell = table.item(row, column)
        if device_key(table, row) == key and cell is not None and cell.text() == text:
            table.selectRow(row)
            return
