"""The L2 Emulation tab: starting on several ports, the devices found on the
ports, and a table that stays put while it refreshes. Names and addresses are
made up; nothing here talks to a server."""

import json as _json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

pytest.importorskip("PyQt5")
from PyQt5.QtCore import Qt                                     # noqa: E402
from PyQt5.QtWidgets import (                                   # noqa: E402
    QApplication, QMessageBox, QTreeWidget, QTreeWidgetItem, QWidget)

import widgets.l2_emulation_tab as T                            # noqa: E402
from utils import l2_peers as P                                 # noqa: E402

URL = "http://tg-lab:5050"


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def said(monkeypatch):
    """What the message boxes said."""
    out = []
    for kind in ("warning", "information", "critical", "question"):
        monkeypatch.setattr(QMessageBox, kind, staticmethod(
            lambda _p, title, text, *a, **k: out.append((title, text))))
    return out


@pytest.fixture
def sent(monkeypatch):
    """Requests that the tab would have sent: [worker, ...]."""
    out = []

    class Signal:
        def __init__(self):
            self.slots = []

        def connect(self, f):
            self.slots.append(f)

        def emit(self, *a):
            for f in self.slots:
                f(*a)

    class Worker:
        def __init__(self, url, json_body=None, timeout_s=0, peers_url=""):
            self.url, self.body = url, json_body
            self.timeout, self.peers_url = timeout_s, peers_url
            self.finished_ok, self.failed = Signal(), Signal()
            self.finished = Signal()

        def start(self):
            out.append(self)

        def isRunning(self):
            return False
    monkeypatch.setattr(T, "_JsonPostWorker", Worker)
    monkeypatch.setattr(T, "_JsonFetchWorker", Worker)
    monkeypatch.setattr(T, "keep", lambda w: w, raising=False)
    # A real thread must be kept: a timer of an earlier test can start one now,
    # and without that Qt ends the whole program.
    import utils.qthread_keepalive as ka
    keep = ka.keep
    monkeypatch.setattr(ka, "keep", lambda w: w if isinstance(w, Worker) else keep(w))
    return out


PORTS = [("lo", "up", 0), ("mgmt0", "up", 1000), ("eth1", "up", 100000),
         ("eth2", "up", 100000), ("eth3", "down", 0), ("cali9", "up", 10000)]


@pytest.fixture
def tab(app, said, sent):
    win = QWidget()
    win.server_url = URL
    win.devices_tab = QWidget(win)
    win.devices_tab.get_server_url = lambda silent=False: win.server_url
    win.removed_interfaces = set()
    win.server_interfaces = [
        {"tg_id": 0, "address": URL, "interfaces": [
            {"name": n, "status": s, "speed": v,
             "mac_address": f"02:00:00:00:00:0{i}"}
            for i, (n, s, v) in enumerate(PORTS)]},
        {"tg_id": 1, "address": "http://other:5050", "interfaces": [
            {"name": "eth7", "status": "up"}]}]
    win.server_tree = QTreeWidget()
    win.server_tree.setSelectionMode(QTreeWidget.ExtendedSelection)
    for server in win.server_interfaces:
        top = QTreeWidgetItem(["", server["address"]])
        win.server_tree.addTopLevelItem(top)
        for i in server["interfaces"]:
            top.addChild(QTreeWidgetItem([i["name"], ""]))
    t = T.L2EmulationTab(win)
    t._timer.stop()
    t.win = win
    t._fetch_url = URL
    yield t
    t._timer.stop()
    t.deleteLater()
    win.deleteLater()


def pick(tab, server, *names):
    top = tab.win.server_tree.topLevelItem(server)
    for i in range(top.childCount()):
        if top.child(i).text(0) in names:
            top.child(i).setSelected(True)


def session(sid, proto="lldp", iface="eth1", running=True, **config):
    return {"session_id": sid, "protocol": proto, "iface": iface,
            "running": running, "config": config, "counters": {
                "frames_sent": 5, "frames_failed": 0, "bytes_sent": 500,
                "uptime_s": 60, "last_error": None}}


def neighbor(name="leaf-1", port="et-0/0/1"):
    return {"sys_name": name, "chassis_id": "02:00:00:00:00:aa",
            "port_id": "651", "port_descr": port, "mgmt_ips": ["192.0.2.1"],
            "via": "LLDP"}


def port(iface, **more):
    return {"iface": iface, "up": True, "speed_mbps": 100000, "mac": "",
            "card": True, "management": False, "management_why": "", **more}


FACTS = [port("mgmt0", management=True), port("eth1"), port("eth2"),
         port("eth3", up=False)]


def heard(proto="bfd", iface="eth1", address="10.0.0.2", **info):
    return {"id": f"{iface}|{proto}|{address}", "iface": iface,
            "protocol": proto, "name": address, "port": "",
            "address": address, "mac": "02:00:00:00:00:bb", "vlan": None,
            "outer_vlan": None, "frames": 9, "left": False, "lost": False,
            "age_s": 1.0, "known_s": 5.0, "source": "heard", "info": info}


def answer(sessions=(), peers=(), lldp=None, ports=FACTS):
    out = P.describe(list(sessions), [dict(p) for p in peers], lldp, ports, {})
    out.update(supported=True, reason="", management_known=True)
    return {"sessions": list(sessions), "peers": out}


def text(tab, row, col):
    item = tab._table.item(row, col)
    return item.text() if item else None


def dialog(tab, *chosen, protocol=""):
    return T._L2ConfigDialog(
        tab, "eth0", tab._known_ports(URL, list(chosen)), list(chosen),
        protocol, "TG 0", tab._management_known)


def listed(dlg):
    tree = dlg._port_tree
    return [tree.topLevelItem(i).text(0) for i in range(tree.topLevelItemCount())]


def accept(dlg):
    dlg._on_accept()
    return dlg.accepted_payload()


# ------------------------------------------------------------ which ports


def test_the_ports_of_this_server_are_offered(tab):
    # Before the server told more: what the tree knows, without containers.
    assert listed(dialog(tab)) == ["mgmt0", "eth1", "eth2", "eth3"]
    tab._on_refresh_ok(answer(lldp={"eth1": [neighbor()]}), 200)
    dlg = dialog(tab)
    assert listed(dlg) == ["eth1", "eth2", "eth3", "mgmt0 (management)"]
    row = dlg._port_tree.topLevelItem(0)
    assert (row.text(1), row.text(2)) == ("up 100G", "leaf-1 et-0/0/1")
    tab.win.removed_interfaces.add("TG 0 - eth2")
    assert "eth2" not in listed(dialog(tab))


def test_ports_chosen_in_the_tree_are_ticked(tab):
    pick(tab, 0, "eth1", "eth2")
    pick(tab, 1, "eth7")                    # of another server
    assert tab._selected_ports(URL) == ["eth1", "eth2"]
    assert dialog(tab, *tab._selected_ports(URL)).chosen_ports() == [
        "eth1", "eth2"]


def test_a_container_port_only_when_chosen(tab):
    assert "cali9" in listed(dialog(tab, "cali9"))


def test_all_leaves_out_the_servers_own_port(tab):
    tab._on_refresh_ok(answer(), 200)
    tab.win.server_interfaces[0]["interfaces"].append(
        {"name": "bond0", "status": "up"})
    dlg = dialog(tab)
    assert dlg.chosen_ports() == [] and not dlg._ok_btn.isEnabled()
    buttons = {b.text(): b for b in dlg.findChildren(T.QPushButton)}
    buttons["All"].click()
    assert dlg.chosen_ports() == ["eth1", "eth2", "eth3"]
    assert dlg._ok_btn.isEnabled() and dlg._ok_btn.text() == "Start on 3 ports"
    assert "No link on eth3" in dlg._summary.text()
    buttons["With link"].click()
    assert dlg.chosen_ports() == ["eth1", "eth2"]
    buttons["None"].click()
    assert dlg.chosen_ports() == []


def test_all_does_nothing_while_the_servers_own_port_is_not_known(tab):
    def usable(dlg):
        return {b.text(): b.isEnabled() for b in dlg.findChildren(T.QPushButton)
                if b.text() in ("All", "With link", "None")}
    off = {"All": False, "With link": False, "None": True}
    assert usable(dialog(tab)) == off               # no answer yet
    got = answer()
    got["peers"]["management_known"] = False        # the server can't tell
    tab._on_refresh_ok(got, 200)
    assert usable(dialog(tab)) == off
    tab._on_refresh_ok(answer(), 200)
    assert all(usable(dialog(tab)).values())


def test_the_own_port_is_known_with_find_peers_off(tab):
    """It was forgotten then, and "All" ticked it."""
    tab._on_refresh_ok(answer(), 200)
    tab._find_box.setChecked(False)
    tab._on_refresh_ok({"sessions": []}, 200)
    dlg = dialog(tab)
    dlg._tick(lambda p: not p["management"] and not p["virtual"])
    assert dlg.chosen_ports() == ["eth1", "eth2", "eth3"]
    # But never that of another server.
    tab.win.server_url = tab._fetch_url = "http://other:5050"
    tab._on_refresh_ok({"sessions": []}, 200)
    assert tab._port_facts == {} and not tab._management_known


def test_with_find_peers_off_the_tree_says_which_ports_have_link(tab):
    """The last answer may be hours old then."""
    tab._on_refresh_ok(answer(), 200)
    tab._find_box.setChecked(False)
    tab._on_refresh_ok({"sessions": []}, 200)
    ports = tab.win.server_interfaces[0]["interfaces"]
    for p in ports:
        p["status"] = {"eth1": "down", "eth3": "up"}.get(p["name"], p["status"])
    ports[:] = [p for p in ports if p["name"] != "eth2"]
    dlg = dialog(tab)
    {b.text(): b for b in dlg.findChildren(T.QPushButton)}["With link"].click()
    assert dlg.chosen_ports() == ["eth3"]
    assert "eth2" not in dlg._ports
    assert dlg._ports["mgmt0"]["management"]
    # The tree read its list at the start. The statistics have a newer one.
    tab.win._live_ports = {URL: [
        {"name": "eth1", "status": "up"}, {"name": "eth3", "status": "down"},
        {"name": "vrf-1", "status": "up"}, {"name": "mgmt0", "status": "up"},
        {"name": "eth4", "status": "up"}]}
    dlg = dialog(tab)
    assert dlg._ports["eth1"]["up"] and not dlg._ports["eth3"]["up"]
    assert "eth4" in dlg._ports and "vrf-1" not in dlg._ports
    assert dlg._ports["mgmt0"]["management"]
    tab.win._live_ports = {"http://other:5050": [{"name": "x", "status": "up"}]}
    assert dialog(tab)._ports["eth3"]["up"]
    del tab.win._live_ports
    # Without any port in the tree the old answer is better than nothing.
    ports[:] = []
    assert "eth2" in dialog(tab)._ports


def test_the_statistics_keep_the_newest_list_of_ports():
    from traffic_client.statistics_section import TrafficGenClientStatisticsSection
    class Window(TrafficGenClientStatisticsSection):
        def __init__(self):
            self.failed_servers, self._pending_stats_data = [], {}

        def update_server_status_icon(self, *_a):
            pass
    win, new = Window(), [{"name": "eth1", "status": "down"}]
    server = {"tg_id": 0, "address": URL, "interfaces": [{"name": "eth1"}]}
    win._on_interfaces_fetched(server, {"interfaces": new})
    win._on_interfaces_fetched(server, {"interfaces": []})
    assert win._live_ports == {URL: new}
    assert server["interfaces"] == [{"name": "eth1"}]       # goes in the session
    win.prune_server_stats(URL, 0)
    assert win._live_ports == {}


def test_the_reason_is_told_at_the_port(tab):
    tab._on_refresh_ok(answer(ports=[port(
        "eth1", management=True, management_why="bond0 <runs> on it")]), 200)
    tree = dialog(tab)._port_tree
    tips = [tree.topLevelItem(i).toolTip(0)
            for i in range(tree.topLevelItemCount())]
    assert any("bond0 &lt;runs&gt; on it" in t for t in tips)


def test_all_never_takes_a_bond_even_with_an_emulation_on_it(tab):
    tab.win.server_interfaces[0]["interfaces"].append(
        {"name": "bond0", "status": "up"})
    tab._on_refresh_ok(answer(ports=FACTS + [port("bond0", card=False)]), 200)
    dlg = dialog(tab)
    {b.text(): b for b in dlg.findChildren(T.QPushButton)}["All"].click()
    assert dlg.chosen_ports() == ["eth1", "eth2", "eth3"]


def test_other_ports_can_be_typed(tab):
    dlg = dialog(tab, "eth1")
    dlg._iface_input.setText("bond0, vlan5  eth1")
    assert dlg.chosen_ports() == ["eth1", "bond0", "vlan5"]


# ------------------------------------------------------------ the request


def test_one_port_is_asked_for_as_before(tab):
    body = accept(dialog(tab, "eth1", protocol="lldp"))["body"]
    assert body["iface"] == "eth1" and body["port_id"] == "eth1"
    assert "ifaces" not in body and "per_port" not in body


@pytest.mark.parametrize("proto,mode", (
    ("lacp", "bundle"), ("lldp", "same"), ("vrrp", "count"),
    ("igmp", "same"), ("pim", "same"), ("bfd", "same")))
def test_several_ports_go_in_one_request(tab, proto, mode):
    dlg = dialog(tab, "eth1", "eth2", protocol=proto)
    got = accept(dlg)
    assert got["protocol"] == proto
    body = got["body"]
    assert body["ifaces"] == ["eth1", "eth2"] and body["per_port"] == mode
    # An older server knows only "iface": without it, it refuses.
    assert "iface" not in body
    assert not dlg._per_port_combo.isHidden()


def test_with_several_ports_each_sends_its_own_name(tab):
    dlg = dialog(tab, "eth1", protocol="lldp")
    assert dlg._lldp_port_id.text() == "eth1"
    dlg._port_tree.topLevelItem(2).setCheckState(0, Qt.Checked)
    assert dlg.chosen_ports() == ["eth1", "eth2"]
    assert dlg._lldp_port_id.text() == ""
    dlg._port_tree.topLevelItem(2).setCheckState(0, Qt.Unchecked)
    assert dlg._lldp_port_id.text() == "eth1"
    dlg._lldp_port_id.textEdited.emit("mine")
    dlg._lldp_port_id.setText("mine")
    dlg._port_tree.topLevelItem(2).setCheckState(0, Qt.Checked)
    assert dlg._lldp_port_id.text() == "mine"


def test_the_choice_per_protocol_is_kept(tab):
    dlg = dialog(tab, "eth1", "eth2", protocol="lacp")
    dlg._per_port_combo.setCurrentIndex(1)
    dlg._per_port_combo.activated.emit(1)
    dlg._proto_combo.setCurrentIndex(dlg._proto_combo.findData("vrrp"))
    assert dlg._per_port_combo.currentData() == "count"
    dlg._proto_combo.setCurrentIndex(dlg._proto_combo.findData("lacp"))
    assert accept(dlg)["body"]["per_port"] == "same"


def test_the_prefilled_virtual_ip_has_room_to_count(tab):
    body = accept(dialog(tab, "eth1", "eth2", protocol="vrrp"))["body"]
    assert int(body["virtual_ips"][0].rsplit(".", 1)[1]) < 200


def test_too_many_sessions_can_not_be_started(tab):
    dlg = dialog(tab, "eth1", "eth2")
    dlg._scale_count_spin.setValue(250)
    assert dlg._ok_btn.isEnabled() and "500 sessions" in dlg._summary.text()
    dlg._scale_count_spin.setValue(251)
    assert not dlg._ok_btn.isEnabled() and "at most" in dlg._summary.text()


def test_the_lacp_flags_are_the_old_number(tab):
    dlg = dialog(tab, "eth1", protocol="lacp")
    assert dlg._lacp_state.value() == 0x05
    for value in (0, 0x3D, 0xFF):
        dlg._lacp_state.setValue(value)
        assert dlg._lacp_state.value() == value
    assert accept(dlg)["body"]["state"] == 0xFF


def test_the_preview_shows_the_ports_own_mac(tab, monkeypatch):
    shown = []
    monkeypatch.setattr(T._L2ConfigDialog, "_show_preview_modal",
                        lambda self, proto, frame: shown.append(bytes(frame)))
    dlg = dialog(tab, "eth1", "eth2", protocol="lldp")
    dlg._on_preview()
    got = P.parse_frame(shown[0])
    assert (got["mac"], got["port"]) == ("02:00:00:00:00:02", "eth1")


# ------------------------------------------------------------- the layout


@pytest.mark.parametrize("proto", list(T._L2ConfigDialog.PER_PORT))
def test_nothing_is_cut_off_and_no_empty_space(tab, monkeypatch, proto):
    monkeypatch.setattr(T._L2ConfigDialog, "_room", lambda self: 1200)
    dlg = dialog(tab, "eth1", "eth2", protocol=proto)
    dlg.show()
    try:
        for _ in range(3):
            QApplication.processEvents()
        view, page = dlg._scroll.viewport(), dlg._scroll.widget()
        assert page.minimumSizeHint().width() <= view.width()
        assert page.height() <= view.height()
        for label in dlg._stack.findChildren(T.QLabel):
            if label.isVisible() and label.wordWrap():
                assert label.height() <= label.heightForWidth(label.width()) + 4
    finally:
        dlg.close()


def test_on_a_small_screen_the_scroll_bar_shows(tab, monkeypatch):
    monkeypatch.setattr(T._L2ConfigDialog, "_room", lambda self: 480)
    dlg = dialog(tab, "eth1", protocol="bfd")
    dlg.show()
    try:
        for _ in range(3):
            QApplication.processEvents()
        assert dlg.height() <= 480
        assert dlg._scroll.verticalScrollBar().isVisible()
        assert dlg._ok_btn.isVisible()
        assert dlg._ok_btn.mapTo(dlg, dlg._ok_btn.rect().bottomLeft()).y() < 480
    finally:
        dlg.close()


def shown(dlg):
    dlg.show()
    for _ in range(4):
        QApplication.processEvents()
    return dlg


def test_a_second_port_makes_room_for_its_row(tab, monkeypatch):
    monkeypatch.setattr(T._L2ConfigDialog, "_room", lambda self: 1200)
    dlg = shown(dialog(tab, "eth1", protocol="lacp"))
    try:
        dlg._tick(lambda p: True)
        for _ in range(4):
            QApplication.processEvents()
        assert dlg._per_port_combo.isVisible()
        assert dlg._scroll.verticalScrollBar().maximum() == 0
    finally:
        dlg.close()


def test_a_size_and_place_of_the_user_are_kept(tab, monkeypatch):
    from PyQt5.QtCore import QRect
    screen = QRect(0, 0, 1600, 1000)
    monkeypatch.setattr(T._L2ConfigDialog, "_screen", lambda self: screen)
    dlg = shown(dialog(tab, "eth1", protocol="lldp"))

    def after(change):
        change()
        for _ in range(4):
            QApplication.processEvents()
        return dlg.geometry()
    try:
        chosen = after(lambda: (dlg.resize(1132, 400), dlg.move(900, 300)))
        assert after(lambda: dlg._scale_count_spin.setValue(3)) == chosen
        assert after(lambda: dlg._iface_input.setText("bo")) != chosen
        # The row "On several ports" is there now: a little higher, once.
        bigger = dlg.geometry()
        assert bigger.topLeft() == chosen.topLeft()
        assert 0 < bigger.height() - chosen.height() < 60
        assert after(lambda: dlg._iface_input.setText("bond")) == bigger
        assert after(lambda: dlg._tick(lambda p: True)) == bigger
        # At the lower edge of the screen it goes up by what it grew.
        after(lambda: (dlg._tick(lambda p: False), dlg._iface_input.clear(),
                       dlg._fit(), dlg.resize(1200, 400)))
        low = after(lambda: dlg.move(100, 595))
        after(lambda: dlg._tick(lambda p: True))
        assert screen.contains(dlg.frameGeometry())
        assert dlg.x() == 100 and dlg.y() < low.y()
    finally:
        dlg.close()


def test_a_row_that_comes_and_goes_makes_the_dialog_no_higher(
        tab, monkeypatch):
    from PyQt5.QtCore import QRect
    screen = QRect(0, 0, 1600, 1000)
    monkeypatch.setattr(T._L2ConfigDialog, "_screen", lambda self: screen)
    dlg = shown(dialog(tab, "eth1", protocol="lldp"))

    def after(change):
        change()
        for _ in range(4):
            QApplication.processEvents()
        return dlg.geometry()

    def cycle():
        after(lambda: dlg._tick(lambda p: False))
        return after(lambda: dlg._tick(lambda p: True))
    try:
        first = cycle()
        assert [cycle() for _ in range(4)] == [first] * 4
        after(lambda: dlg._tick(lambda p: False))
        small = after(lambda: dlg.resize(dlg.width(), 400)).height()
        assert len({cycle().height() for _ in range(4)}) == 1
        assert dlg.height() - small < 60
        after(lambda: dlg._tick(lambda p: False))
        high = after(lambda: dlg.resize(dlg.width(), 900))
        assert cycle() == high                  # it has room already
        # A little below the lower edge, and right at the right one.
        for at in ("below", "right"):
            after(lambda: (dlg._tick(lambda p: False), dlg._fit()))
            after(lambda: dlg.setMinimumWidth(880))
            after(lambda: dlg.resize(1132, 560))
            box = dlg.frameGeometry()
            after(lambda: dlg.move(*(
                (100, 1003 - box.height()) if at == "below"
                else (1600 - box.width(), 50))))
            after(lambda: dlg._tick(lambda p: True))
            assert dlg.frameGeometry().right() <= screen.right()
            button = dlg._ok_btn
            assert button.mapToGlobal(
                button.rect().bottomLeft()).y() <= screen.bottom()
    finally:
        dlg.close()


def test_the_buttons_are_never_below_the_screen(tab, monkeypatch):
    from PyQt5.QtCore import QRect
    screen = QRect(0, 0, 1280, 700)
    monkeypatch.setattr(T._L2ConfigDialog, "_screen", lambda self: screen)
    dlg = dialog(tab, "eth1", protocol="lacp")
    dlg.move(300, 400)
    shown(dlg)
    try:
        for proto in ("lacp", "bfd"):
            dlg._proto_combo.setCurrentIndex(dlg._proto_combo.findData(proto))
            for _ in range(4):
                QApplication.processEvents()
            assert screen.contains(dlg.frameGeometry())
    finally:
        dlg.close()


def test_the_wheel_scrolls_and_changes_no_value(tab, monkeypatch):
    from PyQt5.QtCore import QPoint, QPointF
    from PyQt5.QtGui import QWheelEvent
    monkeypatch.setattr(T._L2ConfigDialog, "_room", lambda self: 420)
    dlg = shown(dialog(tab, "eth1", protocol="bfd"))
    try:
        page = dlg._scroll.widget()
        fields = [f for kind in (T.QAbstractSpinBox, T.QComboBox)
                  for f in page.findChildren(kind) if f.isVisible()]
        assert len(fields) > 5

        def values():
            return [f.text() if hasattr(f, "text") else f.currentText()
                    for f in fields]
        before = values()
        for f in fields:
            f.clearFocus()
            turn = QWheelEvent(
                QPointF(5, 5), QPointF(f.mapToGlobal(QPoint(5, 5))),
                QPoint(0, -120), QPoint(0, -120), Qt.NoButton, Qt.NoModifier,
                Qt.NoScrollPhase, False)
            QApplication.sendEvent(f, turn)
            # Left for the scroll area. Qt hands on only what comes from a
            # real mouse, so that it scrolls can't be seen here.
            assert not turn.isAccepted()
            assert f.focusPolicy() == Qt.StrongFocus
        assert values() == before
    finally:
        dlg.close()


# -------------------------------------------------------------- the start


def start(tab, monkeypatch, *chosen, protocol="lacp"):
    monkeypatch.setattr(T._L2ConfigDialog, "exec_",
                        lambda self: (self._on_accept(), self.result())[1])
    pick(tab, 0, *chosen)
    tab._on_start_clicked(protocol=protocol)


def test_start_and_its_answer(tab, monkeypatch, sent, said):
    start(tab, monkeypatch, "eth1", "eth2")
    w = sent[-1]
    assert w.url == f"{URL}/api/l2/lacp/start"
    assert w.body["ifaces"] == ["eth1", "eth2"] and w.timeout == 60
    w.finished_ok.emit({"protocol": "lacp", "count": 2, "requested": 2,
                        "session_ids": ["a", "b"], "results": [
                            {"iface": "eth1", "session_ids": ["a"], "error": ""},
                            {"iface": "eth2", "session_ids": ["b"], "error": ""}]},
                       200)
    assert said == [] and "started on 2 ports" in tab._info_label.text()
    # The next refresh leaves the line alone for some seconds.
    tab._on_refresh_ok(answer(), 200)
    assert "started on 2 ports" in tab._info_label.text()
    tab._notice_until = 0
    tab._on_refresh_ok(answer(), 200)
    assert tab._info_label.text() == ""


def test_a_port_that_did_not_start_is_named(tab, monkeypatch, sent, said):
    start(tab, monkeypatch, "eth1", "eth2")
    sent[-1].finished_ok.emit({
        "protocol": "lacp", "count": 1, "requested": 2, "session_ids": ["a"],
        "results": [{"iface": "eth1", "session_ids": ["a"], "error": ""},
                    {"iface": "eth2", "session_ids": [], "error": "gone"}]}, 200)
    (title, words), = said
    assert title == "Not all ports started"
    assert "1 of 2" in words and "eth2: gone" in words


def test_an_older_server_is_named_as_the_reason(tab, monkeypatch, sent, said):
    start(tab, monkeypatch, "eth1", "eth2")
    sent[-1].failed.emit("HTTP 400: missing field: iface", 400)
    assert len(said) == 1 and "one port at a time" in said[0][1]


# --------------------------------------------------------------- the table


def test_a_session_shows_its_peer(tab):
    s = [session("a", "bfd", dst_ip="10.0.0.2", my_discriminator=7),
         session("b", "vrrp", "eth2", vrid=9)]
    tab._on_refresh_ok(answer(s, [heard(
        state="Up", discriminator=1, your_discriminator=7, diag="")],
        {"eth2": [neighbor()]}), 200)
    assert tab._table.rowCount() == 3
    assert text(tab, 0, tab.COL_PEER) == "10.0.0.2"
    assert text(tab, 0, tab.COL_PEER_STATE) == "Up · sees us"
    assert text(tab, 0, tab.COL_FRAMES_RX) == "9"
    # No VRRP device there, but LLDP knows what is on the cable.
    assert text(tab, 1, tab.COL_PEER) == "leaf-1"
    assert text(tab, 1, tab.COL_PEER_STATE) == "No VRRP device heard yet"
    # The device without an emulation has a row of its own.
    assert text(tab, 2, tab.COL_STATUS) == "◆ Found"
    assert text(tab, 2, tab.COL_PEER_PORT) == "et-0/0/1"
    assert tab._table.cellWidget(2, tab.COL_ACTION).text() == "Emulate…"
    assert "1</b> running" not in tab._count_chip.text()
    assert "2 peers" in tab._count_chip.text()


def test_emulate_opens_the_dialog_for_that_port(tab, monkeypatch, sent):
    seen = []
    monkeypatch.setattr(T._L2ConfigDialog, "exec_", lambda self: seen.append(
        (self.chosen_ports(), self._proto_combo.currentData())) or 0)
    tab._on_refresh_ok(answer(peers=[heard("pim", "eth2", dr_priority=1)]), 200)
    tab._table.cellWidget(0, tab.COL_ACTION).click()
    assert seen == [(["eth2"], "pim")]


def test_the_start_button_takes_the_tree_not_its_own_click(tab, monkeypatch):
    """clicked() passes False, which must not arrive as the ports."""
    seen = []
    monkeypatch.setattr(tab, "_on_start_clicked",
                        lambda *a: seen.append(a))
    tab._start_btn.click()
    assert seen == [()]


def test_rows_stay_put_while_they_refresh(tab, monkeypatch):
    s = [session("a"), session("b", iface="eth2")]
    tab._on_refresh_ok(answer(s), 200)
    tab._table.selectRow(1)
    button, cell = (tab._table.cellWidget(1, tab.COL_ACTION),
                    tab._table.item(1, tab.COL_FRAMES))
    s[1]["counters"]["frames_sent"] = 1234
    tab._on_refresh_ok(answer(s), 200)
    assert tab._table.cellWidget(1, tab.COL_ACTION) is button
    assert tab._table.item(1, tab.COL_FRAMES) is cell and cell.text() == "1,234"
    # A row goes before it: the same emulation stays selected.
    tab._on_refresh_ok(answer(s[1:]), 200)
    assert [r["sid"] for r in tab._chosen_rows()] == ["b"]
    stopped = []
    monkeypatch.setattr(tab, "_stop_session_by_id", stopped.append)
    tab._table.cellWidget(0, tab.COL_ACTION).click()
    assert stopped == ["b"]


def test_stop_selected_only_with_a_session(tab):
    tab._on_refresh_ok(answer([session("a", "pim")], [heard(
        "lacp", "eth2", actor={"state": 5, "system": "x", "key": 1, "port": 1},
        partner={"state": 0, "system": "y", "key": 1, "port": 1})]), 200)
    assert not tab._stop_btn.isEnabled() and tab._stop_all_btn.isEnabled()
    tab._table.selectRow(1)                 # a found device
    assert not tab._stop_btn.isEnabled()
    tab._table.selectRow(0)
    assert tab._stop_btn.isEnabled()


def test_the_rows_buttons_mean_the_server_of_the_rows(tab, monkeypatch, sent):
    """After a click on another server its answer takes a moment. "Stop"
    went to the new server then, and "Stop all" stopped everything there."""
    tab._on_refresh_ok(answer([session("a")], [heard("pim", "eth2")]), 200)
    tab.win.server_url = "http://other:5050"
    stops, asked = [], []
    monkeypatch.setattr(tab, "_start_l2_stop_worker",
                        lambda url, sids, all_flag: stops.append((url, sids)))
    monkeypatch.setattr(QMessageBox, "question", staticmethod(
        lambda _p, _t, text, *a: asked.append(text) or QMessageBox.Yes))
    tab._table.cellWidget(0, tab.COL_ACTION).click()
    tab._table.selectRow(0)
    tab._stop_btn.click()
    tab._stop_all_btn.click()
    assert stops == [(URL, ["a"]), (URL, ["a"]), (URL, None)]
    assert "tg-lab" in asked[0]
    monkeypatch.setattr(T._L2ConfigDialog, "exec_", lambda self: (
        self._on_accept(), self.result())[1])
    tab._on_start_clicked(["eth2"], "pim")          # a row's button
    assert sent[-1].url.startswith(URL)
    pick(tab, 1, "eth7")
    tab._on_start_clicked()                         # the bar's button
    assert sent[-1].url.startswith("http://other:5050")
    assert sent[-1].body["iface"] == "eth7"


@pytest.mark.parametrize("answers,told", [
    # A second click on Stop, while the row is still there
    ([(200, {"stopped": False, "snapshot": None})], None),
    ([(200, {"stopped": True}), (403, {"error": "it needs the operator role"})],
     "1 could not be stopped, 1 stopped:\nVRRP on eth2: it needs the operator role"),
    ([(None, None)], "1 could not be stopped:\nLLDP on eth1: the server did not answer in time")])
def test_what_stop_says(tab, app, monkeypatch, answers, told):
    """It was the ID, the HTTP status and the JSON of the answer."""
    import requests
    left, boxes = list(answers), []

    def post(url, json=None, **_how):
        code, body = left.pop(0)
        if code is None:
            raise requests.exceptions.ReadTimeout("x")
        reply = requests.Response()
        reply.status_code, reply._content = code, _json.dumps(body).encode()
        return reply
    monkeypatch.setattr(T.requests, "post", post)
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda _p, _t, text, *a: boxes.append(text)))
    tab._on_refresh_ok(answer([session("a"), session("b", "vrrp", "eth2")]), 200)
    refreshed = []
    monkeypatch.setattr(tab, "refresh", lambda *a: refreshed.append(1))
    tab._start_l2_stop_worker(URL, ["a", "b"][:len(answers)], all_flag=False)
    end = time.monotonic() + 5
    while not refreshed and time.monotonic() < end:
        app.processEvents()
        time.sleep(.01)
    assert refreshed and boxes == ([told] if told else [])


@pytest.mark.parametrize("entry", ("Stop", "Start emulation on eth1…"))
def test_the_menu_means_the_server_it_was_opened_for(
        tab, monkeypatch, sent, entry):
    tab._on_refresh_ok(answer([session("a")]), 200)
    stops, opened = [], []
    monkeypatch.setattr(tab, "_start_l2_stop_worker",
                        lambda url, sids, all_flag: stops.append(url))
    monkeypatch.setattr(T._L2ConfigDialog, "exec_", lambda self: (
        self._on_accept(), self.result())[1])

    def menu_open(menu, *_a):
        # Meanwhile the answer of the server chosen since is there.
        tab.win.server_url = tab._fetch_url = "http://other:5050"
        tab._on_refresh_ok({"sessions": []}, 200)
        [a for a in menu.actions() if a.text() == entry][0].trigger()
    monkeypatch.setattr(T.QMenu, "exec_", menu_open)
    tab._on_row_menu(tab._table.visualItemRect(tab._table.item(0, 0)).center())
    urls = stops + [w.url for w in sent if w.body]
    assert len(urls) == 1 and urls[0].startswith(URL)


def test_a_large_selection_is_quick_to_restore(tab):
    many = [session(f"s{n}") for n in range(500)]
    tab._on_refresh_ok(answer(many), 200)
    tab._table.selectAll()
    calls = []
    real = tab._update_buttons
    tab._table.itemSelectionChanged.disconnect()
    tab._table.itemSelectionChanged.connect(lambda: calls.append(1) or real())
    tab._on_refresh_ok(answer(many[1:]), 200)
    assert len(tab._chosen_rows()) == 499 and len(calls) < 5


def test_a_hidden_row_is_never_stopped(tab, sent, said):
    tab._on_refresh_ok(answer([session("a"), session("b", iface="eth2")]), 200)
    tab._table.selectAll()
    tab._filter_edit.setText("eth2")
    assert [r["sid"] for r in tab._chosen_rows()] == ["b"]


def test_the_filter_finds_peers(tab):
    tab._on_refresh_ok(answer([session("a", "pim")], lldp={
        "eth2": [neighbor("spine-7")]}), 200)
    tab._filter_edit.setText("SPINE")
    assert [tab._table.isRowHidden(r) for r in range(2)] == [True, False]


def test_error_columns_only_when_there_is_an_error(tab):
    s = session("a")
    tab._on_refresh_ok(answer([s]), 200)
    assert tab._table.isColumnHidden(tab.COL_ERR)
    s["counters"].update(last_error="OSError: down", frames_failed=2)
    tab._on_refresh_ok(answer([s]), 200)
    assert not tab._table.isColumnHidden(tab.COL_ERR)
    assert not tab._table.isColumnHidden(tab.COL_FAILED)
    tab._set_column(tab.COL_ERR, False)     # the user's choice wins
    tab._on_refresh_ok(answer([s]), 200)
    assert tab._table.isColumnHidden(tab.COL_ERR)


def test_what_a_device_writes_is_never_markup(tab):
    bad = "<img src=x><b>hi</b>"
    tab._on_refresh_ok(answer(lldp={"eth1": [neighbor(bad, bad)]}), 200)
    assert text(tab, 0, tab.COL_PEER) == bad
    tip = tab._table.item(0, tab.COL_PEER).toolTip()
    assert "<img" not in tip and "&lt;img" in tip
    assert "<img" not in tab._details_html(tab._rows[0])
    dlg = dialog(tab)
    assert "<img" not in dlg._port_tree.topLevelItem(0).toolTip(2)


def test_details_show_the_settings_and_the_peer(tab):
    tab._on_refresh_ok(answer(
        [session("a", "bfd", dst_ip="10.0.0.2", my_discriminator=7)],
        [heard(state="Down", discriminator=1, your_discriminator=0,
               diag="path down")]), 200)
    page = tab._details_html(tab._rows[0])
    assert "BFD on eth1" in page and "path down" in page and "10.0.0.2" in page


# ------------------------------------------------------------- the refresh


def test_peers_are_asked_for_only_while_the_tab_is_seen(tab, sent):
    tab.refresh()
    assert sent[-1].peers_url == ""
    tab.win.show()
    tab.show()
    try:
        tab.refresh()
        assert sent[-1].peers_url == f"{URL}/api/l2/peers"
        tab._find_box.setChecked(False)
        assert sent[-1].peers_url == ""
    finally:
        tab.win.hide()


def test_an_answer_of_another_server_is_dropped(tab):
    tab._on_refresh_ok(answer([session("a")], lldp={"eth1": [neighbor()]}), 200)
    assert tab._table.rowCount() == 1       # LLDP answers the LLDP session
    tab.win.server_url = "http://other:5050"
    tab._on_refresh_ok(answer([session("x"), session("y")]), 200)
    assert [r["sid"] for r in tab._rows] == ["a"]
    tab._fetch_url = "http://other:5050"
    tab._on_refresh_ok({"sessions": [session("x")]}, 200)
    assert [r["sid"] for r in tab._rows] == ["x"]
    assert tab._peers() == []               # not those of the first server


def test_rows_of_the_server_before_go_when_the_new_one_is_silent(tab):
    tab._on_refresh_ok(answer([session("a")], lldp={"eth2": [neighbor()]}), 200)
    assert tab._table.rowCount() == 2
    tab._on_refresh_failed("timeout", 0)    # the same server: keep them
    assert tab._table.rowCount() == 2
    tab.win.server_url = tab._fetch_url = "http://other:5050"
    tab._on_refresh_failed("timeout", 0)
    assert tab._table.rowCount() == 0
    assert "does not answer" in tab._info_label.text()
    assert "timeout" in tab._info_label.toolTip()


def test_the_empty_table_says_only_what_is_known(tab):
    def words():
        return tab._empty_text()
    assert "by themselves" in words()
    tab._on_refresh_ok({"sessions": [], "peers": {"missing": True}}, 200)
    assert "by themselves" not in words()
    said = []
    tab._empty.set_message = said.append
    tab._on_refresh_failed("timeout", 0)
    assert "not known" in said[-1] and "No L2 emulation" not in said[-1]


def test_an_old_server_does_not_block_the_next_one(tab, monkeypatch, said):
    tab._on_refresh_failed("nope", 404)
    assert tab._unsupported and tab._timer.interval() == 60_000
    opened = []
    monkeypatch.setattr(T._L2ConfigDialog, "exec_",
                        lambda self: opened.append(1) or 0)
    tab._on_start_clicked()
    assert not opened and said
    tab.win.server_url = "http://other:5050"
    tab._on_start_clicked()                 # not refused for the old one
    assert opened == [1]
    tab._fetch_url = "http://other:5050"
    tab._on_refresh_failed("timeout", 0)
    assert not tab._unsupported
    assert tab._timer.interval() == tab.POLL_INTERVAL_MS
    tab._on_refresh_failed("nope", 404)
    assert tab._count_chip.text() == "unavailable"


def test_a_flooded_port_is_told(tab):
    ports = [port("eth1", busy=True), port("eth2")]
    got = answer([session("a", "pim", iface="eth1"),
                  session("b", "pim", iface="eth2")],
                 [heard("lldp", "eth1")], ports=ports)
    for f in got["peers"]["ports"]:
        f["busy"] = f["iface"] == "eth1"
    tab._on_refresh_ok(got, 200)
    cells = [(tab._table.item(r, tab.COL_IFACE).text(),
              tab._table.item(r, tab.COL_PEER_STATE).text(),
              tab._table.item(r, tab.COL_PEER_STATE).toolTip())
             for r in range(tab._table.rowCount())]
    assert "more frames" in cells[0][1] and "more frames" not in cells[1][1]
    assert "look lost" in cells[2][2]


def test_a_server_without_peers_still_works(tab):
    tab._on_refresh_ok({"sessions": [session("a")],
                        "peers": {"missing": True}}, 200)
    assert tab._table.rowCount() == 1
    assert "upgrade" in tab._info_label.text()
    assert text(tab, 0, tab.COL_PEER_STATE) == ""


def test_one_failed_question_does_not_empty_the_table(tab):
    tab._on_refresh_ok(answer(lldp={"eth1": [neighbor()]}), 200)
    tab._on_refresh_ok({"sessions": [], "peers": None}, 200)
    assert tab._table.rowCount() == 1


def test_the_fetch_worker_joins_both_answers(app, monkeypatch):
    class Answer:
        def __init__(self, code, data):
            self.status_code, self.data, self.text = code, data, ""

        def json(self):
            return self.data
    replies = {}
    monkeypatch.setattr(T.requests, "get",
                        lambda url, **k: replies[url.rsplit("/", 1)[1]])
    for code, data, want in ((200, {"peers": []}, {"peers": []}),
                             (404, None, {"missing": True}), (500, None, None)):
        replies.update(sessions=Answer(200, {"sessions": []}),
                       peers=Answer(code, data))
        got = []
        w = T._JsonFetchWorker(f"{URL}/api/l2/sessions",
                               peers_url=f"{URL}/api/l2/peers")
        w.finished_ok.connect(lambda d, c: got.append((d, c)))
        w.run()
        assert got == [({"sessions": [], "peers": want}, 200)]
