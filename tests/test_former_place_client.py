"""Edit Device can give a device another card. The client left it in the list
of the former one, and a saved session takes the card from that list: after
the next load, Apply moved the device back."""
from unittest.mock import MagicMock

import pytest
import requests

from tests.test_v05428_bgp_ospf_client_removal import (  # noqa: F401
    BGP, IFACE, REFUSED, SERVER, _edit_device, _response, env, isis_env, quiet)
from utils.pending_apply import apply_begins, apply_ended


CARD = "TG 0 - ens9f1"


def in_lists(env):
    return {card: [d["Device Name"] for d in devices] for card, devices in env.tab.main_window.all_devices.items()}


@pytest.mark.parametrize("typed", ["TG 0 - ens9f1", "ens9f1", "Port: ens9f1", "TG 0 - Port: ens9f1"])
def test_the_device_goes_to_the_list_of_its_new_card(env, monkeypatch, typed):  # noqa: F811
    device = BGP.add(env)
    BGP.add(env, name="dev2", device_id="d-2")
    _edit_device(env, monkeypatch, BGP, lambda d: d.iface_input.setText(typed))
    assert in_lists(env) == {IFACE: ["dev2"], CARD: ["dev1"]}
    assert device["Interface"] == CARD
    # the last one leaves no empty list
    _edit_device(env, monkeypatch, BGP, lambda d: d.iface_input.setText(IFACE))
    assert sorted(in_lists(env)[IFACE]) == ["dev1", "dev2"] and len(in_lists(env)) == 1


def test_any_other_change_leaves_it_where_it_is(env, monkeypatch):      # noqa: F811
    BGP.add(env)
    before = env.tab.main_window.all_devices[IFACE]
    _edit_device(env, monkeypatch, BGP, lambda d: d.vlan_input.setText("77"))
    assert env.tab.main_window.all_devices[IFACE] is before and in_lists(env) == {IFACE: ["dev1"]}


def reload(env, monkeypatch, on_answer=lambda: None, **cards):
    """F5, or an event of the server, which has {device: card, or its row}."""
    def get(url, **_kw):
        if url != f"{SERVER}/api/device/database/devices":
            raise REFUSED
        on_answer()
        return _response(200, [{"device_id": device_id.replace("_", "-"), "Status": "Running",
                                **(card if isinstance(card, dict) else {"interface": card})}
                               for device_id, card in cards.items()])

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(env.tab, "_ensure_sse_worker", lambda: None)
    env.tab.reload_devices_from_server()
    env.answered()


@pytest.mark.parametrize("alone", [True, False])
def test_a_reload_before_apply_does_not_list_it_twice(env, monkeypatch, alone):     # noqa: F811
    """The server still has it on the former card. That row came in as a second
    device, and Apply took the first of the two."""
    device = BGP.add(env)
    others = {} if alone else {"d_2": "ngt1"}
    if not alone:
        BGP.add(env, name="dev2", device_id="d-2")
    _edit_device(env, monkeypatch, BGP, lambda d: d.iface_input.setText(CARD))
    there = in_lists(env)
    assert there[CARD] == ["dev1"]
    reload(env, monkeypatch, d_1="ngt1", **others)
    assert in_lists(env) == there and device["_needs_apply"]
    # after Apply the server has it there as well
    device.pop("_needs_apply")
    reload(env, monkeypatch, d_1="ens9f1", **others)
    assert in_lists(env) == there and env.tab.main_window.all_devices[CARD] == [device]


MOVED = {"device_name": "dev1", "interface": "ens9f1", "vlan": 40, "ipv4_address": "203.0.113.1", "ipv4_mask": "30",
         "ipv6_address": "", "ipv6_mask": "64", "ipv4_gateway": "203.0.113.2", "ipv6_gateway": "",
         "loopback_ipv4": "10.255.0.9", "loopback_ipv6": "", "mac_address": "02:00:00:00:00:09", "dhcp_mode": ""}


def selected(env):
    table = env.tab.devices_table
    return [table.item(row, env.tab.COL["Device Name"]).text()
            for row in sorted({item.row() for item in table.selectedItems()})]


def select(env, *names):
    env.tab.update_device_table()
    env.tab._select_cells({device_id: [0, 1] for device_id in names})


def applied(env, monkeypatch):
    """What the button sends for the selected devices."""
    apply_device = env.tab._apply_device_to_server_sync
    monkeypatch.setattr(env.tab, "get_server_url", lambda *_a, **_k: SERVER)
    env.posts.clear()
    for name in selected(env):
        apply_device(SERVER, next(d for devices in env.tab.main_window.all_devices.values() for d in devices
                                  if d["Device Name"] == name))
    return [(sent["device_id"], sent["interface"], str(sent["vlan"]), sent["ipv4"], sent["ipv4_mask"],
             sent["ipv4_gateway"]) for sent in env.sent("/api/device/apply")]


@pytest.mark.parametrize("other_first", [True, False])
@pytest.mark.parametrize("pending", [True, False])
def test_a_device_that_another_client_moved_is_moved_here(env, monkeypatch, pending, other_first):     # noqa: F811
    """With all of its new place. Half of it went back to the server with the next Apply."""
    def other():
        return BGP.add(env, name="same id", iface="TG 1 - ngt1", _needs_apply=pending)

    other_server = other() if other_first else None
    device = BGP.add(env, IPv4="10.77.0.2", Gateway="10.77.0.1", **{"IPv4 Gateway": "10.77.0.1", "VLAN": "10"})
    other_server = other_server or other()
    reload(env, monkeypatch, d_1=MOVED)
    assert env.tab.main_window.all_devices == {CARD: [device], "TG 1 - ngt1": [other_server]}
    assert device["Interface"] == CARD and device["Status"] == "Running" and "Status" not in other_server
    assert device["Gateway"] == "203.0.113.2" and device["Loopback IPv4"] == "10.255.0.9"
    env.tab.main_window.all_devices.pop("TG 1 - ngt1")
    select(env, "d-1")
    assert applied(env, monkeypatch) == [("d-1", "ens9f1", "40", "203.0.113.1", "30", "203.0.113.2")]


def test_a_row_of_before_the_apply_does_not_move_it_back(env, monkeypatch):     # noqa: F811
    """The reload had asked the server, and then the Apply was done."""
    device = BGP.add(env)
    _edit_device(env, monkeypatch, BGP, lambda d: d.iface_input.setText(CARD))
    apply_begins(device)
    reload(env, monkeypatch, on_answer=lambda: apply_ended(device, True), d_1=dict(MOVED, interface="ngt1", vlan=0))
    assert in_lists(env) == {CARD: ["dev1"]} and device["IPv4"] != "203.0.113.1"
    # the next one tells
    reload(env, monkeypatch, d_1="ngt1")
    assert in_lists(env) == {IFACE: ["dev1"]}


@pytest.mark.parametrize("by", ["this client", "another client"])
def test_the_same_devices_are_selected_after_a_reload(env, monkeypatch, by):        # noqa: F811
    """The rows change places. Apply sent the device that was in the row now."""
    device = BGP.add(env)
    for number in "23":
        BGP.add(env, name=f"dev{number}", device_id=f"d-{number}")
    if by == "this client":
        _edit_device(env, monkeypatch, BGP, lambda d: d.iface_input.setText(CARD))
        assert selected(env) == ["dev1"]
    select(env, "d-1", "d-3")
    reload(env, monkeypatch, d_1="ngt1" if by == "this client" else MOVED, d_2="ngt1", d_3="ngt1")
    assert [d["Device Name"] for d in env.tab.main_window.all_devices[CARD]] == ["dev1"]
    assert sorted(selected(env)) == ["dev1", "dev3"]
    assert sorted(sent[:2] for sent in applied(env, monkeypatch)) == [("d-1", "ens9f1"), ("d-3", "ngt1")]
    assert device["Interface"] == CARD


@pytest.mark.parametrize("has_port", [True, False])
def test_edit_device_shows_the_port_that_it_is_on_now(env, monkeypatch, has_port):      # noqa: F811
    """The table is that of the selected ports: it was gone, and Apply did nothing."""
    from PyQt5.QtWidgets import QTreeWidgetItem
    BGP.add(env)
    server = QTreeWidgetItem(env.mw.server_tree, ["TG 0"])
    ports = [QTreeWidgetItem(server, [f"• {name}"]) for name in ("ngt1", *(["ens9f1"] if has_port else []))]
    env.mw.server_tree.setCurrentItem(ports[0])
    _edit_device(env, monkeypatch, BGP, lambda d: d.vlan_input.setText("7"))
    assert "listed under" not in env.boxes[-1][2]
    _edit_device(env, monkeypatch, BGP, lambda d: d.iface_input.setText(CARD))
    assert f"It is listed under {CARD} now." in env.boxes[-1][2]
    assert selected(env) == (["dev1"] if has_port else [])
    assert all(port.isSelected() for port in ports)


@pytest.mark.parametrize("server_selected", [True, False])
def test_edit_device_leaves_the_other_devices_in_the_table(env, monkeypatch, server_selected):      # noqa: F811
    """With no port selected, as after the start, the table has all devices."""
    from PyQt5.QtWidgets import QTreeWidgetItem
    BGP.add(env)
    BGP.add(env, name="dev2", device_id="d-2")
    server = QTreeWidgetItem(env.mw.server_tree, ["TG 0"])
    ports = [QTreeWidgetItem(server, [f"• {name}"]) for name in ("ngt1", "ens9f1")]
    if server_selected:
        env.mw.server_tree.setCurrentItem(server)
    _edit_device(env, monkeypatch, BGP, lambda d: d.iface_input.setText(CARD))
    assert env.tab.devices_table.rowCount() == 2 and selected(env) == ["dev1"]
    assert not any(port.isSelected() for port in ports) and server.isSelected() is server_selected


@pytest.mark.parametrize("by", ["this client", "another client"])
def test_the_keys_act_on_the_device_that_is_selected(env, monkeypatch, by):       # noqa: F811
    """Return, Ctrl+H and Ctrl+J take the current cell. That stayed in its row."""
    from PyQt5.QtCore import Qt
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QLineEdit
    devices = {name: BGP.add(env, name=name, device_id=name.replace("dev", "d-")) for name in ("dev1", "dev2", "dev3")}
    env.tab.update_device_table()
    table, column = env.tab.devices_table, env.tab.COL["VLAN"]
    mine = "dev1" if by == "this client" else "dev2"
    if by == "this client":
        _edit_device(env, monkeypatch, BGP, lambda d: d.iface_input.setText(CARD))
        table.setCurrentCell(table.currentRow(), column)
    else:
        table.setCurrentCell(1, column)
        reload(env, monkeypatch, d_1=MOVED, d_2="ngt1", d_3="ngt1")
    assert selected(env) == [mine] and env.tab._device_in_row(table.currentRow()) == mine.replace("dev", "d-")
    assert table.currentColumn() == column and table.hasAutoScroll()
    for device in devices.values():
        device.pop("_needs_apply", None)
    table.editItem(table.currentItem())
    editor = table.viewport().findChild(QLineEdit)
    editor.selectAll()
    QTest.keyClicks(editor, "77")
    QTest.keyClick(editor, Qt.Key_Return)
    env.app.processEvents()
    assert [name for name, device in devices.items() if device.get("_needs_apply")] == [mine]


@pytest.mark.parametrize("moves", [True, False])
def test_shift_selects_from_the_device_that_was_clicked(env, monkeypatch, moves):     # noqa: F811
    """From its former row it selected all the others, and not the device."""
    from PyQt5.QtCore import Qt
    from PyQt5.QtTest import QTest
    for number in "123456":
        BGP.add(env, name=f"dev{number}", device_id=f"d-{number}")
    env.tab.update_device_table()
    table, column = env.tab.devices_table, env.tab.COL["Device Name"]
    table.sortItems(column)
    row = next(row for row in range(6) if env.tab._device_in_row(row) == "d-3")
    QTest.mouseClick(table.viewport(), Qt.LeftButton, pos=table.visualItemRect(table.item(row, column)).center())
    assert selected(env) == ["dev3"]
    if moves:
        table.setSortingEnabled(False)
        lists = env.tab.main_window.all_devices
        lists[CARD] = [lists[IFACE].pop(2)]
    else:       # a range that was begun goes on
        QTest.keyClick(table, Qt.Key_Down, Qt.ShiftModifier)
    env.tab.update_device_table()
    assert selected(env) == (["dev3"] if moves else ["dev3", "dev4"])
    QTest.keyClick(table, *((Qt.Key_Up,) if moves else (Qt.Key_Down,)), Qt.ShiftModifier)
    # Qt goes on taking it for held down, in the tests after this one too
    QTest.keyRelease(table, Qt.Key_Shift)
    assert selected(env) == (["dev6", "dev3"] if moves else ["dev3", "dev4", "dev5"])


def test_there_is_no_current_cell_when_its_device_is_gone(env):     # noqa: F811
    for number in "123":
        BGP.add(env, name=f"dev{number}", device_id=f"d-{number}")
    env.tab.update_device_table()
    env.tab.devices_table.setCurrentCell(0, 1)
    del env.tab.main_window.all_devices[IFACE][0]
    env.tab.update_device_table()
    assert env.tab.devices_table.currentRow() == -1 and not selected(env)


def test_a_large_selection_is_set_at_once(env):       # noqa: F811
    """One signal for each cell: with 500 devices the window stood still for 2 seconds."""
    for number in range(30):
        BGP.add(env, name=f"dev{number}", device_id=f"d-{number}")
    env.tab.update_device_table()
    env.tab.devices_table.selectAll()
    cells, signals = len(env.tab.devices_table.selectedIndexes()), []
    env.tab.devices_table.itemSelectionChanged.connect(lambda: signals.append(1))
    env.tab.update_device_table()
    assert len(env.tab.devices_table.selectedIndexes()) == cells >= 30 * 12 and len(signals) <= 2


def test_after_reset_interface_the_rows_are_those_of_the_devices(env, monkeypatch):       # noqa: F811
    """They had made-up ids: Force Apply found none of them and did nothing."""
    monkeypatch.setattr(env.tab, "_check_arp_resolution_sync", lambda _d: (True, "ok"))
    for number in "123":
        BGP.add(env, name=f"dev{number}", device_id=f"d-{number}")
    select(env, "d-1", "d-3")
    env.tab.populate_device_table()
    assert sorted(map(env.tab._device_in_row, range(3))) == ["d-1", "d-2", "d-3"]
    assert sorted(selected(env)) == ["dev1", "dev3"]
    BGP.add(env, name="new", device_id="")
    env.tab.populate_device_table()
    assert max(len(env.tab._device_in_row(row)) for row in range(4)) == 36


@pytest.mark.parametrize("known", [True, False])
def test_the_gateway_of_a_lease_is_not_a_configured_one(env, monkeypatch, known):     # noqa: F811
    """It stayed in the table when the next lease brought another one."""
    empty = {"IPv4": "", "IPv6": "", "Gateway": "", "IPv4 Gateway": "", "IPv6 Gateway": "", "dhcp_mode": "client"}
    if known:
        BGP.add(env, **empty)
    for last in ("2", "99"):
        reload(env, monkeypatch, d_1={
            **MOVED, "dhcp_mode": "client", "ipv4_gateway": f"203.0.113.{last}", "dhcp_lease_gateway": f"203.0.113.{last}",
            "ipv6_gateway": f"2001:db8::{last}", "dhcp_lease_gateway6": f"2001:db8::{last}"})
        device, = env.tab.main_window.all_devices[CARD]
        assert {key: device[key] for key in empty} == empty
        env.tab.update_device_table()
        shown = [env.tab.devices_table.item(0, env.tab.COL[c]).text() for c in ("IPv4 Gateway", "IPv6 Gateway")]
        assert shown == [f"203.0.113.{last} (leased)", f"2001:db8::{last} (leased)"]


def test_force_apply_sends_the_devices_that_were_refused(env, monkeypatch):     # noqa: F811
    """A reload while the question was open had moved them to other rows."""
    from PyQt5.QtWidgets import QMessageBox
    refused = [BGP.add(env, name=f"dev{number}", device_id=f"d-{number}") for number in "12"]
    BGP.add(env, name="dev3", device_id="d-3", iface=CARD)
    env.tab.update_device_table()
    for device in refused:
        device["_apply_error_details"] = {"force_supported": True, "conflicting_device_name": "old"}
    env.tab.multi_device_apply_worker = MagicMock(devices_to_apply=list(enumerate(refused)))
    lists = env.tab.main_window.all_devices

    def yes(*_a, **_k):
        lists[IFACE] = lists.pop(IFACE)         # after the other list now
        env.tab.update_device_table()
        return QMessageBox.Yes

    monkeypatch.setattr(QMessageBox, "question", yes)
    env.tab._on_multi_device_apply_finished([], 0, 2)
    assert selected(env) == ["dev1", "dev2"] and all(device["_force_apply"] for device in refused)


def test_force_apply_says_what_happens_to_the_other_device(env, monkeypatch):    # noqa: F811
    """It was "a stale peer row", also when a colleague's device ran there. And
    with the same address nothing was removed, though the question said so."""
    from PyQt5.QtWidgets import QMessageBox
    devices = [BGP.add(env, name=f"dev{number}", device_id=f"d-{number}") for number in "12"]
    env.tab.update_device_table()
    for device, code in zip(devices, ("duplicate_iface_vlan", "duplicate_loopback_ipv4")):
        device["_apply_error_details"] = {
            "force_supported": True, "conflicting_device_name": "theirs", "code": code}
    env.tab.multi_device_apply_worker = MagicMock(devices_to_apply=list(enumerate(devices)))
    asked = []
    monkeypatch.setattr(QMessageBox, "question", lambda _p, title, text, _buttons, usual: (
        asked.append((title, text, usual)), QMessageBox.No)[1])
    env.tab._on_multi_device_apply_finished([], 0, 2)
    (title, text, usual), = asked
    assert title == "Force Apply?" and usual == QMessageBox.No
    assert "• dev1: 'theirs' is on the same interface and VLAN. Force Apply removes it" in text
    assert "• dev2: 'theirs' has the same IPv4 loopback. It stays, and both then use it." in text
    assert "Someone else may be using them" in text and "stale" not in text
    assert not any(device.get("_force_apply") for device in devices)


@pytest.mark.parametrize("gateway", ["10.77.0.254", ""])
def test_bulk_edit_changes_the_gateway_that_bgp_apply_sends(env, gateway):      # noqa: F811
    device = BGP.add(env, Gateway="10.77.0.1", **{"IPv4 Gateway": "10.77.0.1"})
    env.tab._apply_plan_to_device(device, {"IPv4 Gateway": gateway})
    assert device["Gateway"] == device["IPv4 Gateway"] == gateway


@pytest.mark.parametrize("code, says", [
    (404, "Not on the server: select it and click Apply"),
    (500, "The server did not say the status (HTTP 500)")])
def test_the_status_of_a_device_that_was_not_applied(env, monkeypatch, code, says):      # noqa: F811
    """"Database error", after a refused Apply."""
    device = BGP.add(env)
    monkeypatch.setattr(requests, "get", lambda *_a, **_k: _response(code, {}))
    assert env.tab._check_arp_resolution_sync(device) == (False, says)


@pytest.mark.parametrize("mac, shown", [("02:00:00:00:00:99", "02:00:00:00:00:99"), (None, "02:00:00:00:00:01")])
def test_the_mac_in_use_is_shown_and_a_missing_one_changes_nothing(env, mac, shown):     # noqa: F811
    device = BGP.add(env)
    env.tab.update_device_table(env.tab.main_window.all_devices)
    cell = env.tab.devices_table.item(0, env.tab.COL["MAC Address"])
    cell.setText("02:00:00:00:00:01")
    device["MAC Address"] = mac
    env.tab._show_macs_in_use([device])
    assert env.tab.devices_table.item(0, env.tab.COL["MAC Address"]).text() == shown
    assert not env.tab.devices_table.signalsBlocked()


@pytest.mark.parametrize("good, bad", [(1, 0), (0, 1)])
def test_yes_to_force_apply_is_for_one_apply(env, good, bad):       # noqa: F811
    """It stayed with the device: each later Apply removed what was in its
    place, without a question."""
    device = BGP.add(env)
    device["_force_apply"] = True
    env.tab.multi_device_apply_worker = MagicMock(devices_to_apply=[(0, device)])
    env.tab._on_multi_device_apply_finished([], good, bad)
    assert "_force_apply" not in device


@pytest.mark.parametrize("said, shown", [
    ("Failed", "ARP failed: the gateway or another neighbor does not answer"),
    ("Unknown", "ARP is not checked yet"),
    ("ARP pending: Gateway", "ARP pending: Gateway")])
def test_the_status_says_that_it_is_about_arp(env, said, shown):    # noqa: F811
    """"Failed" alone looked as if the Apply had failed."""
    BGP.add(env)
    env.tab.update_device_table()
    env.tab.set_status_icon(0, resolved=False, status_text=said, device_status="Running")
    assert env.tab.devices_table.item(0, env.tab.COL["Status"]).toolTip() == shown
