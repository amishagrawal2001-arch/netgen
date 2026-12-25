"""The Port field of Add, Edit and Paste Device: what can be typed, and the
list with the ports of the server tree."""
import pytest

from tests.adddev_dialog import APP, PORT, dialog, refused, values
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QIcon
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QDialog, QVBoxLayout

from widgets.port_picker import PortField, Ports


def ports(home="0", selected=(), more=0):
    """TG 1, which is selected on the left, and TG 0 with the same names"""
    names = [("ens1f0", ""), ("ens1f1", "down"), ("eno1", "")] + [(f"eth{n}", "") for n in range(more)]
    return Ports([(tg, f"TG {tg} · 192.0.2.1{tg}", [(name, state, QIcon()) for name, state in names])
                  for tg in ("1", "0")], selected, home)


@pytest.mark.parametrize("typed, found", [
    ("TG 0 - ens1f0", ["TG 0 - ens1f0"]),
    ("tg0-ens1f0;TG 1 - Port: ens1f0", ["TG 0 - ens1f0", "TG 1 - ens1f0"]),
    ("ens9f1, Port: ens9f2", ["TG 0 - ens9f1", "TG 0 - ens9f2"]),       # not in the list
    ("TG 1 - bond0, bond0,TG 0 - bond0, ", ["TG 1 - bond0", "TG 0 - bond0"]),
    ("TG 0 - ens-1.100", ["TG 0 - ens-1.100"]),
])
def test_names_can_be_typed(typed, found):
    assert ports().read(typed) == (found, "")


@pytest.mark.parametrize("home, typed, why", [
    ("", "ens9f1", "Choose the port from the list, or type it as TG 1 - ens9f1."),
    ("0", "TG 5 - ens1f0", "There is no TG 5. Choose the port from the list."),
    ("0", "TG 0 -", "'TG 0 -' is no port."),
    ("0", "ens1f0 ens1f1", "'ens1f0 ens1f1' is no port."),
])
def test_what_is_no_port_is_said(home, typed, why):
    assert ports(home).read(f"TG 1 - eno1, {typed}")[1].startswith(why)
    assert ports(home).read(f"TG 1 - eno1, {typed}")[0] == ["TG 1 - eno1"]


def test_a_new_device_starts_on_the_selected_ports_or_on_the_only_one():
    assert ports(selected=["TG 1 - ens1f0", "TG 1 - eno1"]).at_start() == ["TG 1 - ens1f0", "TG 1 - eno1"]
    assert ports().at_start() == ports(home="").at_start() == []
    assert Ports([("3", "TG 3", [("veth0", "", QIcon())])], home="3").at_start() == ["TG 3 - veth0"]


class Window:
    """A dialog with the field, and its open list"""
    def __init__(self, text="", several=True, **known):
        self.box = QDialog()
        self.field = PortField(text, ports(**known), several)
        QVBoxLayout(self.box).addWidget(self.field)
        self.box.show()
        self.open()

    def open(self):
        self.field.setFocus()
        QTest.keyClick(self.field, Qt.Key_Down)
        self.list = self.field._list

    def keys(self, *keys):
        for key in keys:
            (QTest.keyClicks if isinstance(key, str) else QTest.keyClick)(self.list.search, key)

    def click(self, port, x=None):
        rows = self.list.list
        place = rows.visualItemRect(self.list._rows[port]).center()
        place.setX(place.x() if x is None else x)
        QTest.mouseClick(rows.viewport(), Qt.LeftButton, Qt.NoModifier, place)

    def lines(self):
        rows = self.list.list
        rows = [rows.topLevelItem(i) for i in range(rows.topLevelItemCount())]
        return [" ".join(filter(None, (row.text(0), row.text(1)))) for row in rows if not row.isHidden()]


def test_the_list_stays_open_until_all_ports_are_ticked():
    a = Window("bond0", more=30)
    assert a.lines()[:5] == ["TG 1 · 192.0.2.11", "ens1f0", "ens1f1 down", "eno1", "eth0"]
    assert len(a.lines()) == 68 and a.list.list.height() < 400
    a.click("TG 1 - ens1f1")        # a port that is down can be chosen too
    assert a.list.isVisible() and a.field.text() == "TG 1 - ens1f1, TG 0 - bond0"
    a.keys("F1")
    assert a.lines() == ["TG 1 · 192.0.2.11", "ens1f1 down", "TG 0 · 192.0.2.10", "ens1f1 down"]
    a.keys(Qt.Key_Down, Qt.Key_Space)
    assert a.field.chosen() == ["TG 1 - ens1f1", "TG 0 - ens1f1", "TG 0 - bond0"]
    assert a.field._how_many.text() == "3 ports" and a.list._how_many.text() == "3 chosen"
    assert a.field.toolTip().splitlines() == a.field.chosen()
    a.keys(Qt.Key_Up, Qt.Key_Space, Qt.Key_Escape)
    assert not a.list.isVisible() and a.box.isVisible()
    assert a.field.text() == "TG 0 - ens1f1, TG 0 - bond0"
    a.open()
    assert len(a.lines()) == 68 and a.list.list.currentItem().toolTip(0) == "TG 0 - ens1f1"
    QTest.mouseClick(a.list.clear_button, Qt.LeftButton)
    assert a.field.text() == "" and a.list.isVisible()
    a.keys("nonesuch", Qt.Key_Space)
    assert a.lines() == ["No port has this in its name."] and a.field.text() == ""
    a.list.search.setText("eno")
    a.keys(Qt.Key_Return)
    assert a.field.text() == "TG 1 - eno1" and not a.list.isVisible()


def test_a_click_on_the_tick_box_ticks_too():
    """Qt ticked the box as well, and the port was as before."""
    a, seen = Window(), []
    for port, x in (("TG 1 - ens1f0", 12), ("TG 1 - eno1", 12), ("TG 1 - ens1f0", 12), ("TG 1 - eno1", 100)):
        a.click(port, x)
        ticked = [one for one, row in a.list._rows.items() if row.checkState(0) == Qt.Checked]
        assert ticked == a.field.chosen()
        seen.append(a.field.text())
    assert seen == ["TG 1 - ens1f0", "TG 1 - ens1f0, TG 1 - eno1", "TG 1 - eno1", ""]


@pytest.mark.parametrize("typed, search, home, chosen", [
    ("ens1f", "ens1f", "0", []),
    ("TG 0 - eno1, bond0;tg 1 - Port: NS1F", "NS1F", "0", ["TG 0 - eno1", "TG 0 - bond0"]),
    ("ens1f1", "ens1f1", "", []),       # on both servers
])
def test_the_start_of_a_name_is_searched_for(typed, search, home, chosen):
    """It stayed in the field, as a port that no server has."""
    a = Window(typed, home=home)
    assert a.list.search.text() == search and "eno1" not in a.lines()
    assert a.list._how_many.text() == f"{len(chosen)} chosen"
    a.keys(Qt.Key_Escape)
    assert a.field.text() == typed      # nothing was chosen
    a.open()
    a.click("TG 1 - ens1f1")
    assert a.field.chosen() == ["TG 1 - ens1f1"] + chosen
    assert a.list._how_many.text() == f"{len(chosen) + 1} chosen"


def test_a_whole_name_is_not_searched_for():
    for typed, port in (("TG 0 - eno1, ens1f1", "TG 0 - ens1f1"), ("bond0", "TG 0 - bond0")):
        a = Window(typed)
        assert a.list.search.text() == "" and len(a.lines()) == 8
        a.click("TG 1 - ens1f0")
        assert port in a.field.chosen()
    a = Window("ens1f", several=False)      # Edit Device: the device is on it
    assert a.list.search.text() == ""
    a.list.close()
    a.field.setText("ens1f1, eno")
    a.open()
    a.keys(Qt.Key_Return)
    assert a.field.text() == "TG 1 - eno1"


def test_the_name_of_a_server_is_no_port():
    a = Window()
    head = a.list.list.topLevelItem(0)
    a.list._take(head)
    assert a.field.text() == "" and not head.flags() & Qt.ItemIsSelectable


def test_the_arrow_opens_the_list_and_closes_it():
    a = Window()
    a.list.close()
    QTest.mouseClick(a.field._arrow, Qt.LeftButton)
    assert a.list.isVisible()
    # Qt gives a press beside the list to the list first.
    place = a.field._arrow.mapToGlobal(a.field._arrow.rect().center())
    QTest.mousePress(a.list, Qt.LeftButton, Qt.NoModifier, a.list.mapFromGlobal(place))
    assert a.list.testAttribute(Qt.WA_NoMouseReplay)


def test_one_port_is_chosen_with_one_click():
    a = Window("TG 0 - eno1", several=False)
    assert a.list.list.currentItem().toolTip(0) == "TG 0 - eno1"
    assert not hasattr(a.list, "clear_button")
    a.click("TG 1 - ens1f0")
    assert a.field.text() == "TG 1 - ens1f0" and not a.list.isVisible()
    a.field.setText("TG 0 - eno1, TG 1 - eno1")
    assert a.field.problem() == "A device is on one port only."


def test_return_takes_no_port_that_nobody_asked_for():
    a = Window(several=False)
    assert not a.list.list.selectedItems()
    a.keys(Qt.Key_Return)
    assert a.field.text() == "" and not a.list.isVisible()
    a.open()
    a.keys(Qt.Key_Down, Qt.Key_Down, Qt.Key_Return)
    assert a.field.text() == "TG 1 - ens1f1"


def test_one_port_that_is_gone_can_stay():
    for text in ("TG 7 - ens9f9", "TG 0 - Port: ens1f0", "an odd one"):
        a = PortField(text, ports())
        a.setText(text)         # as Edit Device does
        a.tidy()
        assert (a.problem(), a.chosen(), a.text()) == ("", [text], text)


def test_the_vlan_counts_by_itself_only_with_several_devices_on_a_port():
    box = dialog(iface_input="eth0, eth1")
    tick, seen = box.increment_checkbox_vlan, []
    for count in (1, 2, 1, 3):
        box.increment_count.setValue(count)
        seen.append((tick.isChecked(), box.ok_button.text()))
    assert seen == [(False, "Add 2 Devices"), (True, "Add 4 Devices"), (False, "Add 2 Devices"), (True, "Add 6 Devices")]
    tick.setChecked(False)
    for count in (1, 3):
        box.increment_count.setValue(count)
    assert not tick.isChecked()         # as the user has it


def test_without_a_list_the_port_is_typed():
    box = dialog(iface_input="eth0,Port: eth1")
    assert not box.iface_input._arrow.isVisibleTo(box)
    assert refused(box) == ""
    assert values(box)["iface"] == "eth0, eth1"
    assert PORT == dialog().chosen_ports()[0]
    APP.processEvents()
