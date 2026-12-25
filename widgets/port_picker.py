"""The port of a device or stream: a field to type in, with the list of the
server tree.

Add Device and Add Stream take one or several ports, Edit takes one.
"""
import re

from PyQt5.QtCore import QEvent, QPoint, Qt
from PyQt5.QtGui import QColor, QPalette
from PyQt5.QtWidgets import (
    QApplication, QComboBox, QDialog, QDialogButtonBox, QFrame, QGridLayout,
    QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QStyle, QToolButton,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout)

from utils.iface_naming import canonical_iface_key
from utils.stream_ports import stream_key
from widgets.l2_emulation_tab import server_name

HINT_STYLE = "color: #7b818d; font-size: 11px;"    # on light and on dark
NOT_COUNTED = "not counted"     # the state of a port where a stream is not measured
_WITH_TG = re.compile(r"TG\s*(\d+)\s*-\s*(.*)", re.IGNORECASE)


class Ports:
    """The servers and ports of the server tree when a dialog opens. The tree
    is built again every few seconds, so nothing of it is kept here."""

    def __init__(self, servers=(), selected=(), home="", offline=()):
        self.servers = list(servers)    # [("0", "TG 0 · 192.0.2.10", [(port, state, icon)])]
        self.selected = list(selected)  # "TG 0 - ens1f0" for each port selected there
        self.home = home                # the server of a name without TG, "" if not clear
        self.offline = set(offline)     # the servers that do not answer now, as "0"
        self._with_dpdk = [f"TG {tg} - {port}" for tg, _, ports in self.servers
                           for port, state, *_ in ports if state == "DPDK"]

    def at_start(self):
        """What a new device gets: the selected ports, or the only one there
        is. No guess: the first port of most servers is lo."""
        if self.selected:
            return self.selected
        its_own = [f"TG {tg} - {port}" for tg, _, ports in self.servers if tg == self.home
                   for port, *_ in ports]
        return its_own if len(its_own) == 1 else []

    def read(self, text):
        """The ports in `text` as "TG 0 - ens1f0", each once, and what is wrong
        with the others, "" for nothing."""
        found, problem = {}, ""
        known = [tg for tg, *_ in self.servers]
        for typed in filter(None, map(str.strip, re.split("[,;]", text))):
            with_tg = _WITH_TG.fullmatch(typed)
            tg, name = (str(int(with_tg[1])), with_tg[2]) if with_tg else (self.home, typed)
            name = canonical_iface_key(name)
            if not name or re.search(r"\s", name):
                problem = problem or (f"'{typed}' is no port. Choose the port from the list, or "
                                      f"type it as TG {(known or ['0'])[0]} - ens1f0.")
            elif known and not tg:
                problem = problem or (
                    f"Choose the port from the list, or type it as TG {known[0]} - {name}.")
            elif known and tg not in known:
                problem = problem or f"There is no TG {tg}. Choose the port from the list."
            else:
                found[canonical_iface_key(name, tg_id=tg or None)] = True
        return list(found), problem

    def not_for_a_device(self, chosen):
        """Why a device can't be on one of these ports, "" when it can"""
        taken = [port for port in chosen if port in self._with_dpdk]
        return taken and (f"DPDK has {taken[0].partition(' - ')[2]}, and a device needs Linux on "
                          "its port. Choose another port, or unbind the card.") or ""


def tg_of(window, server):
    """"TG 0" for a server in the server tree of the main window."""
    tree = window.server_tree
    servers = getattr(window, "server_interfaces", None) or []
    index = tree.indexOfTopLevelItem(server)
    if 0 <= index < len(servers):
        return f"TG {servers[index].get('tg_id', '0')}"
    # update_server_tree() shows it in a widget, not in the item
    widget = tree.itemWidget(server, 0)
    labels = widget.findChildren(QLabel) if widget else []      # one has only an icon
    return next(filter(None, (label.text().strip() for label in labels)), server.text(0).strip())


def port_key(window, item):
    """"TG 0 - ens1" for a port in the server tree, "" for a server."""
    server = item.parent()
    if server is None:
        return ""
    tg_id, port = tg_of(window, server), item.text(0).replace("• ", "").strip()
    return f"{tg_id} - {port}" if tg_id and port else ""


def known_ports(window, of=""):
    """What the server tree has now, for a dialog that asks for a port. The
    server that is selected there comes first, or that of the port `of`."""
    tree = window.server_tree
    servers = list(map(tree.topLevelItem, range(tree.topLevelItemCount())))
    selected = {tg_of(window, item.parent() or item) for item in tree.selectedItems()}
    if " - " in of:
        selected = {of.partition(" - ")[0].strip()}
    elif not selected and len(servers) == 1:
        selected = {tg_of(window, servers[0])}
    found, its_ports = [], []
    for server in sorted(servers, key=lambda one: tg_of(window, one) not in selected):
        ports = []
        for port in map(server.child, range(server.childCount())):
            key, tip = port_key(window, port), port.toolTip(0)
            state = "down" if tip.endswith(" - Down") else "server offline" if "offline" in tip else port.text(1)
            ports.append((key.partition(" - ")[2], state, port.icon(0)))
            its_ports += [key] if port.isSelected() else []
        tg = tg_of(window, server)
        name = server_name(window, server.text(1)) if server.text(1) else tg
        found.append((tg.replace("TG ", ""), name, ports))
    return Ports(found, its_ports,
                 home=selected.pop().replace("TG ", "") if len(selected) == 1 else "",
                 offline=[str(one.get("tg_id", "0"))
                          for one in getattr(window, "server_interfaces", None) or []
                          if not one.get("online", True)])


def show_port_too(window, iface):
    """The tables have only what is on the ports that are selected in the
    server tree: select this one with them. (All of it, when none is.)"""
    tree = getattr(window, "server_tree", None)
    if not tree or not any(port_key(window, item) for item in tree.selectedItems()):
        return
    for server in map(tree.topLevelItem, range(tree.topLevelItemCount())):
        for port in map(server.child, range(server.childCount())):
            if port_key(window, port) == iface:
                port.setSelected(True)


class PortField(QLineEdit):
    """Its text is what counts: "TG 0 - ens1f0, TG 0 - ens1f1". The arrow and
    the Down key open the list. `none` and `one_only` are what the user reads
    without a port, and with several where one is allowed. A stream can use a
    port that DPDK has, a device can't."""

    def __init__(self, text="", ports=None, several=False, tip="",
                 none="Choose the port for the device.",
                 one_only="A device is on one port only.", for_device=True):
        super().__init__(text)
        self.ports, self.several, self._tip = ports or Ports(), several, tip
        self._none, self._one_only, self._for_device = none, one_only, for_device
        self._as_it_was = "" if several else text
        self._list = None
        self.setPlaceholderText("Choose one or more ports" if several else "Choose the port")
        self._how_many = QLabel(self)
        self._how_many.setStyleSheet(HINT_STYLE)
        self._how_many.setIndent(6)
        self._how_many.ensurePolished()     # with the font of its style, for its width
        self._arrow = QToolButton(self)
        self._arrow.setArrowType(Qt.DownArrow)
        self._arrow.setAutoRaise(True)
        self._arrow.setFocusPolicy(Qt.NoFocus)      # the Down key does the same
        self._arrow.setCursor(Qt.ArrowCursor)
        self._arrow.setToolTip("Show the ports")
        self._arrow.setAccessibleName("Show the ports")
        self._arrow.setVisible(bool(self.ports.servers))
        self._arrow.clicked.connect(self.open_list)
        self.textChanged.connect(self._show_how_many)
        self._show_how_many()
        self.setCursorPosition(0)

    def chosen(self):
        """The ports in the field, in the order in which they are written"""
        text = self.text().strip()
        return [text] if text and text == self._as_it_was else self.ports.read(text)[0]

    def problem(self):
        """What the user has to change, "" for nothing"""
        text = self.text().strip()
        if text and text == self._as_it_was:
            return ""       # also when the server does not have it any more
        chosen, problem = self.ports.read(text)
        if problem or not chosen:
            return problem or self._none
        if not self.several and len(chosen) > 1:
            return self._one_only
        return self.ports.not_for_a_device(chosen) if self._for_device else ""

    def half_typed(self):
        """(the last name, the port it would be) when the user typed only a
        part of a name of the server tree, else ("", ""). The port is "" when
        it is not clear on which server."""
        text = self.text().strip()
        typed = re.split("[,;]", text)[-1].strip()
        name = canonical_iface_key(_WITH_TG.sub(r"\2", typed))
        port = "".join(self.ports.read(typed)[0])
        known = {f"TG {tg} - {one}": one.lower() for tg, _, ports in self.ports.servers
                 for one, *_ in ports}
        if (not name or text == self._as_it_was or port in known
                or not any(name.lower() in one for one in known.values())):
            return "", ""
        return name, port

    def choose(self, ports):
        self.setText(", ".join(ports))
        self.setCursorPosition(0)       # the first name, not the end of the last

    def tidy(self):
        """Write each port as the server tree has it"""
        if self.text().strip() != self._as_it_was:
            self.choose(self.chosen())

    def _show_how_many(self, _text=None):
        """The names of several ports seldom fit into the field."""
        chosen = self.chosen()
        several = len(chosen) > 1
        self._how_many.setText(f"{len(chosen)} ports" if several else "")
        more = [f"and {len(chosen) - 20} more"] if len(chosen) > 20 else []
        self.setToolTip("\n".join(chosen[:20] + more) if several else self._tip)
        self._place()

    def _place(self):
        """The arrow and the number are inside, at the right."""
        high, right = self.height() - 4, self.width() - 2
        for widget, wide in ((self._arrow, high if self.ports.servers else 0),
                             (self._how_many, self._how_many.sizeHint().width()
                              if self._how_many.text() else 0)):
            right -= wide
            widget.setGeometry(right, 2, wide, high)
        self.setTextMargins(0, 0, self.width() - 2 - right, 0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._place()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Down, Qt.Key_F4) and self.ports.servers:
            self.open_list()
        else:
            super().keyPressEvent(event)

    def open_list(self):
        self.setFocus()
        if self._list is None:
            self._list = _PortList(self)
        self._list.open()

    def is_arrow_at(self, place):
        return self._arrow.rect().contains(self._arrow.mapFromGlobal(place))


class PortBox(QComboBox):
    """One port, or one of a few choices that are no port, from the same list
    as that of PortField. A port is shown as "TG 0 - ens1f0"; its data is the
    name under which streams are stored."""

    several = False

    def __init__(self):
        super().__init__()
        self.ports, self.choices, self._list = Ports(), [], None

    def offer(self, choices, ports, current, why_not=""):
        """Fill the list and choose `current`. A port that is not in the list
        is kept, with `why_not` behind its name. Sends no signal."""
        known = [f"TG {tg} - {port}" for tg, _, its_ports in ports.servers
                 for port, *_ in its_ports]
        quiet = self.blockSignals(True)
        self.ports, self.choices = ports, list(choices)
        self.clear()
        for text in self.choices:
            self.addItem(text)
        for port in known:
            self.addItem(port, stream_key(port))
        if current not in self.choices + known:
            self.addItem(current + why_not, stream_key(current))
        self.setCurrentIndex(max(self.findText(current), self.findData(stream_key(current))))
        self.blockSignals(quiet)

    def text(self):
        return self.currentText()

    def chosen(self):
        return [self.currentText()]

    def half_typed(self):
        return "", ""

    def choose(self, chosen):
        self.setCurrentIndex(self.findText(chosen[0]))

    def is_arrow_at(self, place):
        return self.rect().contains(self.mapFromGlobal(place))

    def showPopup(self):
        self._list = _PortList(self)
        self._list.open()

    def hidePopup(self):
        if self._list:
            self._list.close()
        super().hidePopup()


class _PortList(QFrame):
    """All ports, with a search field. With several to choose it stays open."""

    ROWS = 15

    def __init__(self, field):
        super().__init__(field, Qt.Popup)
        self.field = field
        self.setFrameShape(QFrame.StyledPanel)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        # It has the focus all the time, and hands the keys of the list on.
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        self.search.installEventFilter(self)
        layout.addWidget(self.search)

        self.list = QTreeWidget()
        self.list.setFocusPolicy(Qt.NoFocus)
        self.list.setColumnCount(2)
        self.list.setHeaderHidden(True)
        self.list.setRootIsDecorated(False)
        self.list.setUniformRowHeights(True)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.itemClicked.connect(lambda row, _column: self._take(row))
        layout.addWidget(self.list)
        self._half_typed = ""   # the port in the field that is searched for
        self._rows = {}         # {"TG 0 - ens1f0": its row}, also of a choice that is no port
        self._servers = []      # [(the row with the name of the server or None, the rows of its ports)]
        self._fill()
        self._nothing = self._heading("No port has this in its name.")

        if field.several:
            self._how_many = QLabel()
            self._how_many.setStyleSheet(HINT_STYLE)
            self.clear_button, self.done_button = QPushButton("Clear"), QPushButton("Done")
            self.clear_button.setToolTip("Untick every port.")
            self.clear_button.clicked.connect(self._clear)
            self.done_button.clicked.connect(self.close)
            line = QHBoxLayout()
            line.addWidget(self._how_many, 1)
            line.addWidget(self.clear_button)
            line.addWidget(self.done_button)
            layout.addLayout(line)

    def _heading(self, text):
        """A row that cannot be chosen"""
        row = QTreeWidgetItem(self.list, [text])
        row.setFlags(Qt.NoItemFlags)
        row.setForeground(0, self.palette().color(QPalette.Text))
        row.setFirstColumnSpanned(True)
        return row

    def _fill(self):
        servers = self.field.ports.servers
        dark = self.palette().color(QPalette.Base).lightness() < 128
        for text in getattr(self.field, "choices", ()):
            row = self._rows[text] = QTreeWidgetItem(self.list, [text])
            row.setFirstColumnSpanned(True)
        self._servers.append((None, list(self._rows.values())))
        for tg, name, ports in servers:
            heading = None
            if len(servers) > 1 or not ports:
                heading = self._heading(name if ports else f"{name}: no ports known")
                font = heading.font(0)
                font.setBold(True)
                heading.setFont(0, font)
            rows = {}
            for port, state, icon in ports:
                row = rows[f"TG {tg} - {port}"] = QTreeWidgetItem(self.list, [port, state])
                row.setIcon(0, icon)
                # Only _take() ticks. Qt would do it too for a click on the box.
                row.setFlags(row.flags() & ~Qt.ItemIsUserCheckable)
                row.setToolTip(0, f"TG {tg} - {port}")
                row.setForeground(1, QColor(
                    "#6b7280" if state == NOT_COUNTED else "#f87171" if dark else "#b91c1c"))
            self._rows.update(rows)
            self._servers.append((heading, list(rows.values())))

    def open(self):
        """Below the field, or above it where the screen ends"""
        name, self._half_typed = self.field.half_typed()
        self._show_ticks()
        self.search.clear()
        self._filter("")
        wide = self.list.sizeHintForColumn(0) + 16
        self.list.setColumnWidth(0, wide)
        self.list.setMinimumWidth(wide + self.list.sizeHintForColumn(1) + 8
                                  + self.style().pixelMetric(QStyle.PM_ScrollBarExtent))
        lines = max(3, min(self.ROWS, self.list.topLevelItemCount() - 1))   # without _nothing
        self.list.setFixedHeight(
            lines * self.list.sizeHintForRow(0) + 2 * self.list.frameWidth())
        self.adjustSize()
        self.resize(max(self.width(), self.field.width()), self.height())
        screen = self.field.screen().availableGeometry()
        at = self.field.mapToGlobal(QPoint(0, self.field.height()))
        if at.y() + self.height() > screen.bottom():
            at.setY(max(screen.top(), at.y() - self.field.height() - self.height()))
        at.setX(max(screen.left(), min(at.x(), screen.right() - self.width())))
        self.move(at)
        self.show()
        self.search.setText(name)
        self.search.setFocus()
        self.list.scrollToItem(self.list.currentItem() or self.list.topLevelItem(0))

    def _chosen(self):
        """The ports in the field, without the half-typed one: that is what
        the user searches for, and what is ticked replaces it."""
        return [port for port in self.field.chosen() if port != self._half_typed]

    def _show_ticks(self):
        if not self.field.several:
            return
        chosen = self._chosen()
        for port, row in self._rows.items():
            row.setCheckState(0, Qt.Checked if port in chosen else Qt.Unchecked)
        self._how_many.setText(f"{len(chosen)} chosen")
        self.clear_button.setEnabled(bool(self.field.text()))

    def _filter(self, text):
        """Show the ports with this text in their names, and go to the first.
        Without a text, to one that is chosen: Return must not take just any."""
        text, shown = text.strip().lower(), []
        for heading, rows in self._servers:
            fit = [row for row in rows if text in row.text(0).lower()]
            for row in rows:
                row.setHidden(text not in row.text(0).lower())
            if heading:
                heading.setHidden(bool(text) and not fit)
            shown += fit
        self._nothing.setHidden(bool(shown) or not text)
        chosen = [self._rows[port] for port in self.field.chosen() if port in self._rows]
        self.list.clearSelection()
        self.list.setCurrentItem(next(iter(shown if text else chosen), None))

    def _take(self, row):
        """The user clicked this port, or pressed a key on it."""
        port = next((port for port, one in self._rows.items() if one is row), None)
        if port and not self.field.several:
            self.field.choose([port])
            self.close()
        elif port:
            row.setCheckState(0, Qt.Unchecked if row.checkState(0) == Qt.Checked else Qt.Checked)
            typed = [one for one in self._chosen() if one not in self._rows]
            self.field.choose([one for one, its_row in self._rows.items()
                               if its_row.checkState(0) == Qt.Checked] + typed)
            self._show_ticks()

    def _clear(self):
        self.field.clear()
        self._show_ticks()
        self.search.setFocus()

    def eventFilter(self, _search, event):
        if event.type() != QEvent.KeyPress:
            return False
        key, row = event.key(), self.list.currentItem()
        if key in (Qt.Key_Up, Qt.Key_Down, Qt.Key_PageUp, Qt.Key_PageDown):
            QApplication.sendEvent(self.list, event)
        elif key == Qt.Key_Space:       # no port has one in its name
            self._take(row)
        elif key in (Qt.Key_Return, Qt.Key_Enter):
            # What was searched for is what the user wants.
            if row and (not self.field.several
                        or self.search.text() and row.checkState(0) != Qt.Checked):
                self._take(row)
            self.close()
        else:
            return False
        return True

    def mousePressEvent(self, event):
        # A click on the arrow closes the list. Qt then gives the same click to
        # the arrow, and the list would open again.
        self.setAttribute(Qt.WA_NoMouseReplay, self.field.is_arrow_at(event.globalPos()))
        super().mousePressEvent(event)


class PastePortDialog(QDialog):
    """Which port copied devices or streams go to, or with `several` which
    ports. `texts` are those of PortField."""

    def __init__(self, parent, count, ports, what="device", several=False, **texts):
        super().__init__(parent)
        self.setWindowTitle(f"Paste {what}" if count == 1 else f"Paste {count} {what}s")
        self.setMinimumWidth(420)
        chosen = ports.at_start()
        self.port_input = PortField(chosen[0] if len(chosen) == 1 else "", ports,
                                    several=several, **texts)
        label = QLabel("Paste to ports" if several else "Paste to port")
        label.setBuddy(self.port_input)
        layout = QGridLayout(self)
        layout.setVerticalSpacing(14)
        layout.addWidget(label, 0, 0)
        layout.addWidget(self.port_input, 0, 1)
        buttons = QDialogButtonBox()
        self.paste_button = buttons.addButton("Paste", QDialogButtonBox.AcceptRole)
        buttons.addButton("Cancel", QDialogButtonBox.RejectRole).clicked.connect(self.reject)
        self.paste_button.clicked.connect(self._paste)
        layout.addWidget(buttons, 1, 0, 1, 2)
        self.port_input.setFocus()

    def _paste(self):
        problem = self.port_input.problem()
        if problem:
            QMessageBox.warning(self, "No Port", problem)
            self.port_input.setFocus()
        else:
            self.accept()

    def port(self):
        return self.port_input.chosen()[0]

    def chosen(self):
        return self.port_input.chosen()
