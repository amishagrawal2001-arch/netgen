"""The Telemetry tab and its windows, with servers that are made up here."""
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest
from PyQt5.QtCore import QCoreApplication, QEvent, QPoint, Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import (
    QApplication, QFileDialog, QMainWindow, QMessageBox, QStyle, QStyleOptionComboBox)

from tests.test_telemetry_client import A, B, lldp, switch
from utils import telemetry_bring, telemetry_client as tc
from utils import telemetry_series as ts
from widgets.dpdk_cards import color
from widgets.telemetry_chart import Charts
from widgets.telemetry_connect_dialog import ConnectDialog
from widgets.telemetry_install_dialog import TelemetryInstallDialog
from widgets.telemetry_report_window import ReportWindow
from widgets.telemetry_server_dialog import TelemetryServerDialog
from widgets.telemetry_switch_dialog import SwitchDialog
from widgets.telemetry_tab import TelemetryTab
from widgets.telemetry_values_window import GRAPH, NOW, OVER_TIME, Choice, Page, ValuesWindow

PASSWORD = "switch-Secret-1"
CHECKS = {"can_start": True, "summary": "The install can start.",
          "checks": [{"id": "internet", "name": "Internet", "state": "ok", "text": "There."}]}
NO_INTERNET = {"can_start": False, "summary": "1 thing to fix first.", "checks": [
    {"id": "internet", "name": "Internet", "state": "stop", "can_bring": True, "text": "No answer.",
     "fix": "Use the client."}]}


class Servers:
    """Answers instead of utils.telemetry_client.ask, and remembers what was asked."""

    def __init__(self):
        self.calls, self.answers, self.lock = [], {}, threading.Lock()
        self.set(A, "/api/telemetry/status", {
            "installed": True, "state": "ready", "text": "", "port": 9090, "server": "tgen-a",
            "servers": [], "switches": [
                switch("switch-a", 11),
                switch("switch-c", 13, "login_refused", ago=None, label="Login refused",
                       text="The switch refused the user name or the password.", user="reader",
                       has_password=True, encryption="none")]})
        self.set(B, "/api/telemetry/status", {"installed": False, "switches": [], "servers": [],
                                              "server": "tgen-b", "state": "not_installed"})
        self.set(A, "/api/telemetry/neighbors", {"ports": {"ens5": [lldp("switch-a", "198.51.100.11")]}})
        self.set(B, "/api/telemetry/neighbors", {"ports": {"ens5": [lldp("switch-d", "198.51.100.14")]}})
        self.set(A, "/api/telemetry/login", {"user": "netgen", "password": "db-Secret-2", "port": 9090})

    def set(self, server, path, data=None, error="", code=200, method=""):
        self.answers[server, method, path] = tc.Answer(data, error, code)

    def ask(self, server, path, body=None, method="", seconds=8):
        with self.lock:
            self.calls.append((server, method or ("GET" if body is None else "POST"), path, body))
        if "/history?" in path:
            path, _mark, query = path.partition("?")
            body = {k: v[0] for k, v in parse_qs(query).items()}
        answer = self.answers.get((server, method or ("GET" if body is None else "POST"), path)) \
            or self.answers.get((server, "", path))
        if callable(answer):
            return answer(body)
        return answer or tc.Answer(None, f"nothing here for {path}", 500)

    def sent(self, method):
        return [(s, p, b) for s, m, p, b in self.calls if m == method]


@pytest.fixture
def servers(monkeypatch):
    made = Servers()
    monkeypatch.setattr(tc, "ask", made.ask)
    return made


@pytest.fixture
def window(qapp):
    made = QMainWindow()
    made.server_interfaces = [{"tg_id": "0", "address": A, "online": True},
                              {"tg_id": "1", "address": B, "online": True}]
    made.show()
    yield made
    for child in QApplication.topLevelWidgets():
        if child is not made and child.parent() is made:
            child.close()
    made.close()
    made.deleteLater()
    # Only a loop of events deletes it, and the tests have none: its windows went
    # on asking a server that doesn't exist, and later tests waited for that.
    QCoreApplication.sendPostedEvents(made, QEvent.DeferredDelete)


def until(true, what="", seconds=5):
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, what or "It did not happen in time."
        QApplication.processEvents()
        time.sleep(0.005)


@pytest.fixture
def tab(window, servers):
    made = TelemetryTab(window)
    made.main_window = window
    window.setCentralWidget(made)
    made.refresh()
    until(lambda: not made._asking and len(made._looks) == 2)
    yield made
    made.cleanup_threads()
    until(lambda: not made._asking)


def texts(tab):
    return {tab.table.item(r, 1).text(): [tab.table.item(r, c).text() for c in range(7)]
            for r in range(tab.table.rowCount())}


def choose(tab, *names):
    tab.table.clearSelection()
    model = tab.table.selectionModel()
    for row in range(tab.table.rowCount()):
        if tab.table.item(row, 1).text() in names:
            model.select(tab.table.model().index(row, 0), model.Select | model.Rows)
    assert len(tab.chosen_keys()) == len(names)


# ------------------------------------------------------------------ the tab

def test_the_table_and_the_line_below(tab):
    said = texts(tab)
    assert said["switch-a"][0] == "● Receiving" and said["switch-a"][3] == "TG 0, ens5"
    assert said["switch-c"][0] == "■ Login refused" and said["switch-c"][6] == "never"
    assert said["switch-d"][0] == "○ Found"
    assert tab.count.text() == "● 1 of 2 receiving, 1 more found"
    assert "refused the user name or the password" in tab.why.text()
    assert tab.address.text() == "http://tgen-a:9090"
    assert tab.add_button.isVisible() and not tab.install_button.isVisible()
    assert not tab.edit_button.isEnabled()


def test_the_buttons_follow_the_choice(tab, servers):
    choose(tab, "switch-a")
    assert tab.edit_button.isEnabled() and tab.stop_button.isEnabled()
    assert not tab.start_button.isEnabled()
    choose(tab, "switch-a", "switch-c")
    assert not tab.edit_button.isEnabled() and tab.remove_button.isEnabled()
    # The choice stays when new answers come, also with another order.
    tab.table.sortItems(1, Qt.DescendingOrder)
    tab.refresh()
    until(lambda: not tab._asking)
    assert {r.name for r in tab.chosen("switch")} == {"switch-a", "switch-c"}
    choose(tab, "switch-d")
    assert tab.add_button.isEnabled() and not tab.start_button.isEnabled()


def collector_is(tab, made, state, **more):
    status = made.answers[A, "", "/api/telemetry/status"].data
    made.set(A, "/api/telemetry/status", {**status, "state": state, **more})
    tab.refresh()
    until(lambda: not tab._asking)


OFF = {"state": "off", "label": "Stopped", "started": False, "ago": None,
       "text": "Nothing is read from it."}


def test_nothing_runs_before_start(tab, servers, monkeypatch):
    """Started with the first switch, after a question."""
    collector_is(tab, servers, "stopped", text="The telemetry server is stopped.", switches=[
        switch("switch-a", 11, **OFF), switch("switch-b", 12, **OFF)])
    assert texts(tab)["TG 0 · tgen-a"][0] == "● Stopped" == texts(tab)["switch-a"][0]
    assert tab.count.text() == "● no switch started, 1 more found"
    assert tab.why.text() == "TG 0 · tgen-a: Nothing is read or stored. Select it and press Start."
    assert tab.query_title.text().endswith("(stopped)")
    servers.set(A, "/api/telemetry/switches/s11", {}, method="PUT")
    servers.set(A, "/api/telemetry/run", {"ok": True})
    asked = []
    monkeypatch.setattr(QMessageBox, "exec_", lambda box: asked.append(box.text()) or 0)
    monkeypatch.setattr(QMessageBox, "clickedButton", lambda box: None)
    choose(tab, "switch-a")
    assert tab.start_button.isEnabled() and not tab.stop_button.isEnabled()
    tab.start_button.click()
    assert asked == ["The telemetry server on TG 0 · tgen-a is stopped."] and not servers.sent("PUT")
    monkeypatch.setattr(QMessageBox, "clickedButton", lambda box: box.buttons()[0])
    tab.start_button.click()
    until(lambda: not tab._busy)
    assert [c[1:] for c in servers.calls if c[1] in ("PUT", "POST")] == [
        ("PUT", "/api/telemetry/switches/s11", {"started": True}),
        ("POST", "/api/telemetry/run", {"do": "start"})]
    assert tab.status.text() == "TG 0 · tgen-a, switch-a: started."
    # Both chosen: no question. Another program took the port meanwhile.
    servers.set(A, "/api/telemetry/run", {"ok": True, "port": 9091})
    choose(tab, "TG 0 · tgen-a", "switch-a")
    tab.start_button.click()
    until(lambda: not tab._busy)
    assert tab.status.text().endswith("Another program has port 9090: queries go to port 9091 now.")
    assert len(asked) == 2 and len(servers.sent("POST")) == 2


def test_the_telemetry_server_stops_and_starts_again(tab, servers):
    servers.set(A, "/api/telemetry/run", {"ok": True})
    choose(tab, "TG 0 · tgen-a")
    assert not tab.start_button.isEnabled() and not tab.remove_button.isEnabled()
    assert not tab.edit_button.isEnabled() and not tab.values_button.isEnabled()
    tab.stop_button.click()
    until(lambda: not tab._busy)
    assert servers.sent("POST")[-1][2] == {"do": "stop"}
    collector_is(tab, servers, "problem", text="The database does not run: disk full.")
    assert texts(tab)["TG 0 · tgen-a"][0] == "■ Does not run" and "disk full" in tab.why.text()
    choose(tab, "TG 0 · tgen-a")
    assert tab.start_button.isEnabled()
    servers.set(A, "/api/telemetry/run", None, "The services did not start: no room", 503)
    tab.start_button.click()
    until(lambda: not tab._busy)
    assert tab.status.text() == "TG 0 · tgen-a: The services did not start: no room."


def test_another_netgen_server_is_started(tab, servers):
    collector_is(tab, servers, "ready", servers=[{"name": "tgen-b", "address": B, "up": False,
                                                  "started": False}])
    servers.set(A, "/api/telemetry/servers", {"servers": []}, method="PUT")
    choose(tab, "TG 1 · tgen-b")
    tab.start_button.click()
    until(lambda: not tab._busy)
    assert servers.sent("PUT") == [(A, "/api/telemetry/servers", {"servers": [
        {"name": "tgen-b", "address": B, "started": True}]})]


def test_what_was_added_is_chosen_for_start(tab, servers, monkeypatch):
    status = servers.answers[A, "", "/api/telemetry/status"].data
    servers.set(A, "/api/telemetry/status", {**status, "switches": status["switches"] + [
        switch("switch-d", 14, **OFF)]})
    monkeypatch.setattr(SwitchDialog, "exec_", lambda dialog: setattr(
        dialog, "saved", {"id": "s14", "name": "switch-d", "started": False}) or 1)
    choose(tab, "switch-d")
    tab.add()
    assert tab.status.text() == "switch-d is saved. Press Start."
    until(lambda: not tab._asking)
    assert [r.name for r in tab.chosen("switch")] == ["switch-d"] and tab.start_button.isEnabled()


def test_stop_asks_the_collector_for_each(tab, servers):
    for n in (11, 13):
        servers.set(A, f"/api/telemetry/switches/s{n}", {"id": f"s{n}"}, method="PUT")
    choose(tab, "switch-a", "switch-c")
    tab.stop()
    until(lambda: not tab._busy)
    assert servers.sent("PUT") == [(A, f"/api/telemetry/switches/s{n}", {"started": False}) for n in (11, 13)]
    assert tab.status.text() == "switch-a, switch-c: stopped."


def test_a_refusal_is_shown_in_words(tab, servers):
    servers.set(A, "/api/telemetry/switches/s11", None, "This needs the role operator", 403, "PUT")
    choose(tab, "switch-a")
    tab.stop()
    until(lambda: not tab._busy)
    assert tab.status.text() == "switch-a: This needs the role operator."


def test_remove_asks_first(tab, servers, monkeypatch):
    asked = []
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **_k: asked.append(a[2]) or QMessageBox.No)
    choose(tab, "switch-a")
    tab.remove()
    assert "switch-a" in asked[0] and not servers.sent("DELETE")
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_k: QMessageBox.Yes)
    servers.set(A, "/api/telemetry/switches/s11", {}, method="DELETE")
    tab.remove()
    until(lambda: not tab._busy)
    assert [p for _s, p, _b in servers.sent("DELETE")] == ["/api/telemetry/switches/s11"]


def kept(servers):
    """The server that remembers what was found"""
    def put(body):
        status = servers.answers[A, "", "/api/telemetry/status"].data
        now = {k: dict(v) for k, v in status["found"].items()}
        for one in body["found"]:
            now.setdefault(one["key"], {}).update({k: v for k, v in one.items() if k != "key"})
        now = {k: {a: b for a, b in v.items() if b} for k, v in now.items()}
        status["found"] = {k: v for k, v in now.items() if v}
        return tc.Answer({"found": status["found"]}, "", 200)
    servers.set(A, "/api/telemetry/found", method="PUT")
    servers.answers[A, "PUT", "/api/telemetry/found"] = put


def done(tab):
    until(lambda: not tab._busy and not tab._asking and not tab._again)


def test_the_table_can_be_emptied_and_filled_again(tab, servers, monkeypatch):
    """Everything selected, Remove: what was found too, and the telemetry server."""
    collector_is(tab, servers, "ready", found={})
    kept(servers)
    servers.set(A, "/api/telemetry/run", {"ok": True, "port": 9090})
    status = servers.answers[A, "", "/api/telemetry/status"].data
    for one in ("s11", "s13"):
        servers.answers[A, "DELETE", f"/api/telemetry/switches/{one}"] = lambda _b, one=one: (
            status.update(switches=[s for s in status["switches"] if s["id"] != one]),
            tc.Answer({}, "", 200))[1]
    asked = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a: asked.append(a[2]) or QMessageBox.Yes)
    tab.table.selectAll()
    assert tab.remove_button.isEnabled() and tab.remove_button.text() == "Remove"
    tab.remove_button.click()
    done(tab)
    assert not texts(tab), "also not as found: the cable of switch-a is still there"
    done(tab)
    assert len(asked) == 1 and "Stop the telemetry server on TG 0 · tgen-a" in asked[0]
    assert "Read switch-a, switch-c no longer?" in asked[0] and "stay on the server" in asked[0]
    ways = [(p.rsplit("/", 1)[-1], b) for _s, m, p, b in servers.calls if m in ("POST", "PUT")]
    assert ways[0] == ("run", {"do": "stop"}) and ways[1][0] == "found", "it stops before it is out"
    assert "Show Removed" in tab.status.text() and "Show Removed" in tab._nothing()
    assert tab.count.text() == "● no switch yet" and not tab.address.isVisible()
    # And back. Nothing starts by that.
    status["state"] = "stopped"
    assert tab.removed_button.text() == "Show Removed (4)"
    tab.removed_button.click()
    said = texts(tab)
    assert {v[0] for v in said.values()} == {"● Removed"} and len(said) == 4
    choose(tab, "switch-d")
    assert tab.remove_button.text() == "Bring Back" and not tab.add_button.isEnabled()
    assert not tab.edit_button.isEnabled()
    tab.table.selectAll()
    assert not tab.start_button.isEnabled()
    tab.remove_button.click()
    until(lambda: not tab._removed)
    done(tab)
    assert len(asked) == 1 and not tab.removed_button.isVisible()
    assert texts(tab)["switch-d"][0] == "○ Found" and texts(tab)["TG 0 · tgen-a"][0] == "● Stopped"
    assert len(servers.sent("POST")) == 1


def test_a_found_device_goes_without_a_question(tab, servers, monkeypatch):
    collector_is(tab, servers, "ready", found={})
    kept(servers)
    monkeypatch.setattr(QMessageBox, "question", lambda *a: pytest.fail("nothing is lost by that"))
    choose(tab, "switch-d")
    tab.remove_button.click()
    until(lambda: "switch-d" not in texts(tab))
    done(tab)
    assert servers.sent("PUT") == [(A, "/api/telemetry/found",
                                    {"found": [{"key": "switch-d", "hidden": True}]})]
    assert tab.count.text() == "● 1 of 2 receiving"


def test_a_found_device_is_corrected(tab, servers, monkeypatch):
    from widgets.telemetry_found_dialog import FoundDialog
    collector_is(tab, servers, "ready", found={})
    kept(servers)
    opened = []

    def fill(name, address):
        def exec_(dialog):
            opened.append(dialog)
            dialog.name.setText(name)
            dialog.address.setText(address)
            return 1
        monkeypatch.setattr(FoundDialog, "exec_", exec_)
    fill("Leaf 4", "192.0.2.44")
    choose(tab, "switch-d")
    assert tab.edit_button.isEnabled()
    tab.edit_button.click()
    until(lambda: "Leaf 4" in texts(tab))
    done(tab)
    assert texts(tab)["Leaf 4"][:3] == ["○ Found", "Leaf 4", "192.0.2.44"]
    (row,) = [r for r in tab._rows if r.name == "Leaf 4"]
    assert (row.about["name"], row.about["address"]) == ("Leaf 4", "192.0.2.44"), "for Add Switch"
    # Added with that name, it is not found once more.
    status = servers.answers[A, "", "/api/telemetry/status"].data
    status["switches"].append(switch("Leaf 4", 44, address="192.0.2.44"))
    tab.refresh()
    done(tab)
    assert not [r for r in tab._rows if r.kind == "found"]
    status["switches"].pop()
    tab.refresh()
    done(tab)
    # Back to what was found: the server has nothing to remember.
    fill("switch-d", "")
    monkeypatch.setattr(FoundDialog, "exec_", lambda dialog: (dialog.back.click(), 1)[1])
    choose(tab, "Leaf 4")
    tab.edit_button.click()
    until(lambda: "switch-d" in texts(tab))
    done(tab)
    assert status["found"] == {}


def test_the_window_for_a_found_device(window):
    from PyQt5.QtWidgets import QDialogButtonBox
    from widgets.telemetry_found_dialog import FoundDialog
    made = FoundDialog(window, {"name": "sw", "address": "192.0.2.1", "as_found": {
        "name": "sw", "address": "192.0.2.1"}}, "TG 0, ens5")
    save = made.buttons.button(QDialogButtonBox.Save)
    assert save.isEnabled() and not made.back.isEnabled()
    assert made.changes() == {"name": "", "address": ""}, "nothing to remember"
    made.address.setText("192.0.2.1 x")
    assert not save.isEnabled()
    made.address.setText(" 192.0.2.7 ")
    assert save.isEnabled() and made.back.isEnabled()
    assert made.changes() == {"name": "", "address": "192.0.2.7"}


def test_an_older_server_can_not_remember_it(tab):
    choose(tab, "switch-d")
    assert not tab.remove_button.isEnabled() and not tab.edit_button.isEnabled()
    assert "too old" in tab.remove_button.toolTip()


def test_another_netgen_server_is_read_without_a_window(tab, monkeypatch):
    read = []
    monkeypatch.setattr(tc, "read_servers", lambda *a: read.append(a) or "")
    choose(tab, "TG 1 · tgen-b")
    assert tab.add_button.text() == "Add"
    tab.add()
    until(lambda: not tab._busy)
    assert read == [(A, [B])]


def test_a_server_that_does_not_answer_keeps_its_rows(tab, servers):
    servers.set(A, "/api/telemetry/status", None, "no answer", 0)
    tab.refresh()
    until(lambda: not tab._asking)
    assert texts(tab)["switch-a"][0] == "● Not known" and tab.count.text() == "● no answer"
    assert "no answer" in tab.why.text().lower()


def test_an_offline_collector_is_not_receiving(tab, window, servers):
    window.server_interfaces[0]["online"] = False
    servers.calls.clear()
    tab.refresh()
    until(lambda: not tab._asking)
    assert texts(tab)["switch-a"][0] == "● Not known" and not [c for c in servers.calls if c[0] == A]
    assert tab.why.text() == "TG 0 · tgen-a: The server is offline."


def test_not_installed_and_older_servers(tab, servers):
    servers.set(A, "/api/telemetry/status", servers.answers[B, "", "/api/telemetry/status"].data)
    tab.refresh()
    until(lambda: not tab._asking)
    assert tab.install_button.isVisible() and not tab.add_button.isVisible()
    assert not tab.address.isVisible() and not tab.connect_button.isVisible()
    assert tab.server_button.isVisible() and "Install Telemetry" in tab.why.text()
    assert set(texts(tab)) == {"switch-a", "switch-d"}
    for server in (A, B):
        servers.set(server, "/api/telemetry/status", {"error": "The requested URL was not found"},
                    "The requested URL was not found", 404)
    tab._looks.clear()
    tab.refresh()
    until(lambda: not tab._asking)
    assert tab._empty._label.isVisible() and "older netgen" in tab._empty._label.text()
    assert not tab.install_button.isVisible()


def test_no_server(window, servers, qapp):
    window.server_interfaces = []
    tab = TelemetryTab(window)
    tab.main_window = window
    window.setCentralWidget(tab)
    tab.refresh()
    assert "There is no server yet" in tab._empty._label.text() and not servers.calls
    tab.cleanup_threads()


def test_the_login_is_only_there_when_asked_for(tab):
    assert not tab.login_text.isVisible() and not tab.password_button.isVisible()
    tab._toggle_login()
    until(lambda: tab.login_text.isVisible())
    assert "db-Secret-2" in tab.login_text.text()
    tab._copy_password()
    assert QApplication.clipboard().text() == "db-Secret-2"
    tab._toggle_login()
    assert not tab.login_text.isVisible() and "db-Secret-2" not in tab.login_text.text()


def test_a_viewer_reads_why_there_is_no_login(tab, servers):
    servers.set(A, "/api/telemetry/login", None, "forbidden", 403)
    tab._toggle_login()
    until(lambda: tab.status.text())
    assert not tab.login_text.isVisible()


# ----------------------------------------------------------- Add / Edit Switch

def test_add_asks_the_switch_before_it_saves(window, servers):
    made = SwitchDialog(window, A, "TG 0", {"name": "switch-d", "address": "198.51.100.14", "port": 6030})
    made.show()
    servers.set(A, "/api/telemetry/switches/test", {"ok": True, "text": "The switch answers.", "missing": []})
    servers.set(A, "/api/telemetry/switches", {"id": "s14", "name": "switch-d"})
    made.user.setText("reader")
    made.password.setText(PASSWORD)
    made.save()
    until(lambda: made.saved)
    paths = [p for _s, p, _b in servers.sent("POST")]
    assert paths == ["/api/telemetry/switches/test", "/api/telemetry/switches"]
    body = servers.sent("POST")[1][2]
    assert (body["port"], body["password"], body["encryption"]) == (6030, PASSWORD, "none")
    assert body["data"] == ["ports", "drops", "queues", "sessions"]


@pytest.mark.parametrize("older", [False, True])
def test_the_window_says_how_far_the_test_is(window, servers, older):
    """It was silent for half a minute after Add Switch."""
    made = SwitchDialog(window, A, "TG 0", {"name": "switch-d", "address": "198.51.100.14"})
    made.show()
    made._clock.setInterval(20)
    ends, saves = threading.Event(), threading.Event()
    servers.answers[A, "POST", "/api/telemetry/switches/test"] = lambda _b: (
        ends.wait(5), tc.Answer({"ok": True, "text": "The switch answers.", "missing": []}, "", 200))[1]
    servers.answers[A, "POST", "/api/telemetry/switches"] = lambda _b: (
        saves.wait(5), tc.Answer({"id": "s14", "name": "switch-d"}, "", 200))[1]
    far = {"text": "The switch sends values. Waits for the rest…", "seconds": 3,
           "wanted": ["ports", "drops", "queues", "sessions"], "came": ["ports", "drops"],
           "refused": ["queues"]}
    ask, looks = servers.ask, []

    def with_progress(server, path, body=None, method="", seconds=8):
        if "/switches/test/" in path:
            looks.append(path)
            return tc.Answer({"error": "The requested URL was not found on the server."}, "x", 404) \
                if older else tc.Answer(far, "", 200)
        return ask(server, path, body, method, seconds)
    tc.ask = with_progress          # the fixture puts the old one back
    assert not made.bar.isVisible()
    made.save()
    assert made.bar.isVisible() and "Asks the switch" in made.said.text(), "at once"
    assert not made.save_button.isEnabled() and made.cancel_button.isEnabled()
    if older:
        made._began -= 12
        until(lambda: looks and "12 s" in made.said.text() and not made._looking)
        until(lambda: not made._called)
        assert len(looks) == 1 and made.bar.maximum() == 0, "it is not asked again and again"
    else:
        until(lambda: "Waits for the rest" in made.said.text())
        assert "Here: ports, drops · Refused: queues · Still to come: BGP, OSPF, IS-IS" in made.said.text()
        assert (made.bar.value(), made.bar.maximum()) == (3, 4)
        (_server, _path, body), = servers.sent("POST")
        assert looks[0].endswith("/" + body["progress"])
    ends.set()
    until(lambda: "Adds it to the list" in made.said.text())
    assert made.bar.isVisible() and "Here:" not in made.said.text()
    assert "progress" not in servers.sent("POST")[-1][2] or len(servers.sent("POST")) == 1
    saves.set()
    until(lambda: made.saved)
    assert not made._clock.isActive()


def test_the_window_is_closed_while_it_tests(window, servers):
    made = SwitchDialog(window, A, "TG 0", {"name": "switch-d", "address": "198.51.100.14"})
    made.show()
    ends = threading.Event()
    servers.answers[A, "POST", "/api/telemetry/switches/test"] = lambda _b: (
        ends.wait(5), tc.Answer({"ok": True, "text": "", "missing": []}, "", 200))[1]
    made.save()
    made.reject()
    assert not made._clock.isActive()
    ends.set()
    until(lambda: servers.calls)
    for _ in range(30):
        QApplication.processEvents()
        time.sleep(0.005)
    assert made.saved is None and len(servers.sent("POST")) == 1, "nothing is added after Cancel"


def test_several_switches_need_the_login_only_once(tab, monkeypatch):
    rows = [SimpleNamespace(kind="found", started=False, hidden=False, about={"name": n, "address": ip, "port": 32767})
            for n, ip in (("sw-1", "198.51.100.21"), ("sw-2", "198.51.100.22"),
                          ("sw-3", "198.51.100.23"))]
    monkeypatch.setattr(tab, "chosen", lambda *_kinds: rows)
    seen = []

    def use(dialog):
        seen.append(dialog.settings())
        if len(seen) == 3:              # Cancel ends it
            return 0
        if len(seen) == 1:
            dialog.user.setText("reader")
            dialog.password.setText(PASSWORD)
            dialog.encryption.setCurrentIndex(1)
            dialog.port.setValue(57400)
        dialog.saved = {"name": dialog.name.text()}
        return 1
    monkeypatch.setattr(SwitchDialog, "exec_", use)
    tab.add()
    assert [s["name"] for s in seen] == ["sw-1", "sw-2", "sw-3"]
    assert [s["address"][-2:] for s in seen] == ["21", "22", "23"]
    assert (seen[0]["user"], seen[0]["password"]) == ("", "")
    for later in seen[1:]:
        assert (later["user"], later["password"], later["encryption"], later["port"]) == (
            "reader", PASSWORD, "tls", 57400)


def test_a_switch_that_refuses_is_only_saved_on_a_yes(window, servers, monkeypatch):
    made = SwitchDialog(window, A, "TG 0", {"name": "switch-d", "address": "198.51.100.14"})
    made.show()
    servers.set(A, "/api/telemetry/switches/test", {"ok": False, "text": "The switch refused the login."})
    asked = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **_k: asked.append(a[2]) or QMessageBox.No)
    monkeypatch.setattr(QMessageBox, "exec_", lambda *_a: QMessageBox.No)
    made.password.setText(PASSWORD)
    made.save()
    until(lambda: "refused the login" in made.said.text() and not made._busy)
    assert [p for _s, p, _b in servers.sent("POST")] == ["/api/telemetry/switches/test"]
    assert made.saved is None and made.isVisible()


def test_edit_sends_no_password_that_was_not_typed(window, servers):
    known = servers.answers[A, "", "/api/telemetry/status"].data["switches"][1]
    made = SwitchDialog(window, A, "TG 0", known)
    made.show()
    assert made.password.text() == "" and made.password.placeholderText() == "Not changed"
    assert "password" not in made.settings()
    made.every.setValue(30)
    servers.set(A, "/api/telemetry/switches/s13", {"id": "s13", "name": "switch-c"}, method="PUT")
    made.save()                         # how often needs no test
    until(lambda: made.saved)
    (_server, path, body), = servers.sent("PUT")
    assert path.endswith("/s13") and body["every"] == 30 and "password" not in body


@pytest.mark.parametrize("field, value, says", [
    ("address", "", "address of the switch"), ("name", "", "a name")])
def test_what_is_missing_is_named(window, servers, field, value, says):
    made = SwitchDialog(window, A, "TG 0", {"name": "switch-d", "address": "198.51.100.14"})
    getattr(made, field).setText(value)
    made.save()
    assert says in made.said.text() and not servers.calls


def test_all_fields_are_in_sight(window):
    made = SwitchDialog(window, A, "TG 0", {"name": "switch-d", "address": "198.51.100.14"})
    made.show()
    QApplication.processEvents()
    for field in (made.port, made.encryption_note, made.own):
        assert field.visibleRegion().boundingRect().width() == field.width()


# ------------------------------------------------------------------ to install

def install_window(window, monkeypatch, servers, checks=CHECKS):
    servers.set(B, "/api/admin/install_tool/telemetry/log", {"running": False, "log": ""})
    servers.set(B, "/api/admin/install_checks/telemetry?fresh=1", checks)
    made = TelemetryInstallDialog(window, [B, A], {A: "TG 0", B: "TG 1"}, B)
    made.show()
    until(lambda: made.go.isEnabled())
    return made


def finish(servers, log, code):
    servers.set(B, "/api/admin/install_tool/telemetry/log",
                {"running": False, "log": log, "return_code": code})


def test_install_starts_nothing(window, servers, monkeypatch):
    read = []
    monkeypatch.setattr(tc, "read_servers", lambda *a: read.append(a) or "")
    made = install_window(window, monkeypatch, servers)
    assert made.go.text() == "Install" and "can start" in made.checks.text()
    servers.set(B, "/api/admin/install_tool/telemetry", {"started": True})
    servers.set(B, "/api/admin/install_tool/telemetry/log", {"running": True, "log": "[INFO] Downloads"})
    made.go.click()
    until(lambda: made.log.isVisible())
    finish(servers, "[INFO] Downloads Telegraf\nTELEMETRY-RESULT ok reason=\n", 0)
    made.page._ask_log()
    until(lambda: made.installed and made.go.text() == "Done")
    assert not read and "press Start" in made.status.text()
    assert [p for _s, p, _b in servers.sent("POST")] == ["/api/admin/install_tool/telemetry"]
    assert "Downloads Telegraf" in made.log.toPlainText()
    made.go.click()
    assert not made.isVisible()


@pytest.mark.parametrize("newer, says", [
    ({"telegraf": "1.41.0"}, "brings Telegraf 1.41.0 (1.40.0 is installed)."), ({}, "repairs it.")])
def test_newer_programs_are_offered(tab, window, servers, newer, says):
    """An upgrade of netgen brings their versions, but does not install them."""
    status = {**servers.answers[A, "", "/api/telemetry/status"].data, "newer": newer,
              "collector": {"version": "1.40.0"}, "database": {"version": "3.17.0"}}
    status["switches"] = [{**switch("switch-a", 11), "started": True}]
    servers.set(A, "/api/telemetry/status", status)
    tab.refresh()
    until(lambda: not tab._asking and "switch-c" not in texts(tab))
    assert bool(newer) == ("can get Telegraf 1.41.0 (1.40.0 is installed)" in tab.why.text())
    servers.set(A, "/api/admin/install_tool/telemetry/log", {"running": False, "log": ""})
    servers.set(A, "/api/admin/install_checks/telemetry?fresh=1", CHECKS)
    made = TelemetryInstallDialog(window, [A], {A: "TG 0"}, A)
    made.show()
    until(lambda: made.go.isEnabled())
    assert says in made.status.text() and "stored values stay" in made.status.text()
    assert made.page.short == f"Installed, ready {'for the newer programs' if newer else 'to install again'}"
    made.close()


def test_a_failed_install_says_why(window, servers, monkeypatch):
    made = install_window(window, monkeypatch, servers)
    servers.set(B, "/api/admin/install_tool/telemetry", {"started": True})
    finish(servers, "[ERROR] x\nTELEMETRY-RESULT failed reason=The disk is full.\n", 1)
    made.go.click()
    until(lambda: "The disk is full." in made.status.text())
    assert made.go.text() == "Check Again" and made.go.isEnabled() and not made.installed


def test_an_install_that_runs_already_is_followed(window, servers):
    servers.set(B, "/api/admin/install_tool/telemetry/log", {"running": True, "log": "[INFO] Step 1\n"})
    made = TelemetryInstallDialog(window, [B], {B: "TG 1"}, B)
    made.show()
    until(lambda: "Step 1" in made.log.toPlainText())
    assert not made.go.isEnabled() and not servers.sent("POST")
    finish(servers, "[INFO] Step 1\n[✓] Telegraf and Prometheus run again.\n"
           "TELEMETRY-RESULT ok reason=\n", 0)
    made.page._ask_log()
    until(lambda: made.go.text() == "Done")
    assert "installed again and runs" in made.status.text()


def test_a_server_without_internet_gets_the_files(window, servers, monkeypatch):
    brought = []

    def bring(server, say, progress, stop):
        say("Copies Telegraf to the server")
        progress(50)
        brought.append(server)
    monkeypatch.setattr(telemetry_bring, "bring", bring)
    made = install_window(window, monkeypatch, servers, NO_INTERNET)
    assert made.go.text() == "Download and Install" and "Use the client" not in made.checks.text()
    servers.set(B, "/api/admin/install_tool/telemetry", {"started": True})
    finish(servers, "TELEMETRY-RESULT ok reason=\n", 0)
    made.go.click()
    until(lambda: made.go.text() == "Done")
    assert brought == [B]


def test_the_download_through_this_computer_can_be_cancelled(window, servers, monkeypatch):
    def bring(_server, _say, _progress, stop):
        if not made.again:
            until(stop)
            raise telemetry_bring.DownloadStopped()
    monkeypatch.setattr(telemetry_bring, "bring", bring)
    made = install_window(window, monkeypatch, servers, NO_INTERNET)
    made.again = False
    assert made.stop_button.isHidden()
    made.go.click()
    until(made.stop_button.isVisible)
    made.stop_button.click()
    until(lambda: "Cancelled. Nothing was installed." in made.status.text())
    assert made.stop_button.isHidden() and not servers.sent("POST")
    # It is not cancelled at once the next time.
    made.again = True
    servers.set(B, "/api/admin/install_tool/telemetry", {"started": True})
    finish(servers, "TELEMETRY-RESULT ok reason=\n", 0)
    assert made.go.text() == "Download and Install"
    made.go.click()
    until(lambda: made.go.text() == "Done")


def test_a_failed_download_can_be_tried_again(window, servers, monkeypatch):
    def bring(*_a):
        raise telemetry_bring.NotBrought("This computer can't reach dl.example.")
    monkeypatch.setattr(telemetry_bring, "bring", bring)
    made = install_window(window, monkeypatch, servers, NO_INTERNET)
    made.go.click()
    until(lambda: "reach dl.example" in made.status.text())
    assert made.go.text() == "Try Again" and made.go.isEnabled() and not servers.sent("POST")


def test_something_else_missing_stops_it(window, servers, monkeypatch):
    both = {**NO_INTERNET, "checks": NO_INTERNET["checks"] + [
        {"id": "disk", "name": "Disk space", "state": "stop", "text": "100 MB free."}]}
    made = install_window(window, monkeypatch, servers, both)
    assert made.go.text() == "Check Again" and "100 MB free" in made.checks.text()


# ------------------------------------------------- the files for such a server

@pytest.fixture
def small_server():
    got = {}

    class Handler(BaseHTTPRequestHandler):
        def do_PUT(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            got[self.path] = data
            answer = b'{"error": "The file is damaged"}' if b"bad" in data else b"{}"
            self.send_response(400 if b"bad" in data else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *_a):
            pass
    http = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{http.server_port}", got
    http.shutdown()
    http.server_close()


def file(name, here=False, data=b"x" * 600000):
    return {"program": name, "name": f"{name}.tar.gz", "url": f"https://dl.example/{name}.tar.gz",
            "size": len(data), "sha256": "0" * 64, "here": here}


def test_only_missing_files_are_brought(small_server, monkeypatch):
    server, got = small_server

    def download(release, dest, progress, should_stop):
        with open(dest, "wb") as f:
            f.write(b"x" * release.size)
        progress(release.size, release.size)
    monkeypatch.setattr(telemetry_bring, "download", download)
    said, shown = [], []
    telemetry_bring.bring(server, said.append, shown.append, lambda: False,
                          [file("telegraf"), file("prometheus", here=True)])
    assert list(got) == ["/api/telemetry/files/telegraf.tar.gz"]
    assert got["/api/telemetry/files/telegraf.tar.gz"] == b"x" * 600000
    assert said[0].startswith("Downloads Telegraf from dl.example")
    assert shown == sorted(shown) and shown[-1] == 100


def test_why_a_file_was_not_taken(small_server, monkeypatch):
    server, _got = small_server
    monkeypatch.setattr(telemetry_bring, "download",
                        lambda release, dest, *_a: open(dest, "wb").write(b"bad"))
    with pytest.raises(telemetry_bring.NotBrought, match="The file is damaged"):
        telemetry_bring.bring(server, print, lambda _p: None, lambda: False,
                              [file("telegraf", data=b"bad")])


# ------------------------------------------------------------------ the report

REPORT = {"state": "ready", "level": "bad", "verdict": "570 packets lost, all of them in switch-a.",
          "steps": [{"name": "Sent by tgen-a", "port": "ens5", "count": 1000000, "unit": "packets"},
                    {"name": "Out of switch-a", "port": "e2", "count": 999430, "unit": "packets",
                     "fewer": 570, "why": "dropped in queue 3"},
                    {"name": "Received by tgen-b", "port": "ens5", "count": 999430, "unit": "packets"}],
          "facts": [{"name": "Drops", "text": "<in queue 3>", "level": "warn"}], "notes": ["A note."]}


def stream(**more):
    return {"id": "1", "name": "storage", "port": "ens5", "to_port": "ens5", "to_url": B,
            "sent": 1000000, "received": 999430, "unit": "packets", "began_ago": 700,
            "ended_ago": 100, "settings": {"frame_size": 1500}, **more}


def report(tab, servers, tests=(stream(),), answer=REPORT, **chosen):
    servers.set(A, "/api/telemetry/tests", {"server": "tgen-a", "neighbors": {}, "tests": list(tests)})
    servers.set(B, "/api/telemetry/tests", {"server": "tgen-b", "neighbors": {}, "tests": []})
    servers.set(A, "/api/telemetry/report", answer)
    made = ReportWindow(tab.main_window, tab, **chosen)
    made.show()
    return made


def test_the_report_and_its_file(tab, servers, tmp_path, monkeypatch):
    made = report(tab, servers)
    until(lambda: made._shown)
    assert made.verdict.text() == REPORT["verdict"] and len(made.way.steps) == 3
    assert "&lt;in queue 3&gt;" in made.facts.text() and "A note." in made.facts.text()
    made.copy()
    assert "570 packets lost" in QApplication.clipboard().text()
    path = tmp_path / "report.html"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_k: (str(path), ""))
    made.save()
    text = path.read_text(encoding="utf-8")
    assert "570 packets lost" in text and "1500" in text and "<in queue 3>" not in text
    made.grab()                         # the drawing


def test_the_stream_that_was_asked_for_comes_first(tab, servers):
    made = report(tab, servers, (stream(ended_ago=5), stream(id="2", name="backup", port="ens6")),
                  stream="2")
    until(lambda: made._shown)
    assert "backup" in made._shown["title"]


def test_it_waits_for_the_last_counts(tab, servers):
    made = report(tab, servers, answer={"state": "waiting", "seconds": 1, "text": "Waits for it."})
    until(lambda: "Waits for it" in made.verdict.text())
    assert not made.save_button.isEnabled() and made._timer.isActive()
    servers.set(A, "/api/telemetry/report", REPORT)
    until(lambda: made._shown)


def test_no_test_and_a_fault(tab, servers):
    made = report(tab, servers, ())
    until(lambda: "No test in the last 24 hours" in made.verdict.text())
    assert not made.copy_button.isEnabled()
    assert made._timer.isActive(), "a test that begins now is found without a click"
    servers.set(A, "/api/telemetry/tests", None, "timed out", 0)
    made.look()
    until(lambda: "timed out" in made.status.text())


# ------------------------------------------ telemetry servers somewhere else

SECRET = "central-Secret-3"
WRITE = "/api/v1/write"
CENTRAL = {"id": "d1", "name": "central", "address": "http://metrics.example:9090" + WRITE,
           "login": "password", "user": "me", "has_secret": True, "any_certificate": False, "started": True,
           "state": "sending", "label": "Sending", "text": "", "ago": 2.0}


def with_servers(tab, servers, *destinations):
    status = servers.answers[A, "", "/api/telemetry/status"].data
    servers.set(A, "/api/telemetry/status", {**status, "destinations": list(destinations)})
    tab.refresh()
    until(lambda: not tab._asking)


def test_a_telemetry_server_in_the_table(tab, servers, monkeypatch):
    with_servers(tab, servers, CENTRAL, {**CENTRAL, "id": "d2", "name": "lab", "ago": None,
                                         "state": "login_refused", "label": "Login refused",
                                         "text": "lab.example refused the login."})
    said = texts(tab)
    assert said["central"][0] == "● Sending" and said["central"][2] == "metrics.example:9090"
    assert said["central"][6] in ("2 s ago", "3 s ago")
    assert said["lab"][0] == "■ Login refused" and tab.count.text().endswith(", 1 not sending")
    choose(tab, "lab")
    assert tab.why.text() == ("lab: lab.example refused the login. Select it and press Edit… to "
                              "change them.")
    assert tab.edit_button.isEnabled() and not tab.values_button.isEnabled()
    choose(tab, "central", "switch-a")
    assert not tab.edit_button.isEnabled() and tab.stop_button.isEnabled()
    for path in ("destinations/d1", "switches/s11"):
        servers.set(A, f"/api/telemetry/{path}", {}, method="PUT")
        servers.set(A, f"/api/telemetry/{path}", {}, method="DELETE")
    tab.stop()
    until(lambda: not tab._busy)
    assert {(p, b["started"]) for _s, p, b in servers.sent("PUT")} == {
        ("/api/telemetry/destinations/d1", False), ("/api/telemetry/switches/s11", False)}
    asked = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **_k: asked.append(a[2]) or QMessageBox.Yes)
    choose(tab, "central", "switch-a")
    tab.remove()
    until(lambda: not tab._busy)
    assert "Read switch-a no longer?" in asked[0] and "Send nothing more to central?" in asked[0]
    assert "stored login is deleted" in asked[0] and len(servers.sent("DELETE")) == 2


def test_add_a_telemetry_server(tab, servers, monkeypatch):
    with_servers(tab, servers)
    servers.set(A, "/api/telemetry/destinations/test", {"ok": True, "text": "It took a test value."})
    servers.set(A, "/api/telemetry/destinations", {"id": "d1", "name": "central"})
    seen = []

    def use(dialog):
        dialog.show()
        assert not dialog.user.isVisible() and not dialog.secret.isVisible()
        dialog.save()
        seen.append(dialog.said.text())
        dialog.address.setText("metrics.example:9090")
        assert dialog.sends_to.text() == "http://metrics.example:9090" + WRITE
        dialog.name.setText("central")
        dialog.login.setCurrentIndex(1)
        assert dialog.user.isVisible() and "unencrypted" in dialog.login_note.text()
        dialog.save()
        seen.append(dialog.said.text())
        dialog.user.setText("me")
        dialog.save()
        seen.append(dialog.said.text())
        dialog.secret.setText(SECRET)
        dialog.save()
        until(lambda: dialog.saved)
        return 1
    monkeypatch.setattr(TelemetryServerDialog, "exec_", use)
    tab.server_button.click()
    for text, word in zip(seen, ("Give the address", "Give the user name", "Give the password")):
        assert word in text
    assert [p.rsplit("/", 1)[1] for _s, p, _b in servers.sent("POST")] == ["test", "destinations"]
    assert servers.sent("POST")[1][2] == {
        "name": "central", "address": "http://metrics.example:9090" + WRITE, "login": "password",
        "user": "me", "secret": SECRET, "any_certificate": False}


def test_a_certificate_is_only_asked_about_with_https(window, servers):
    made = TelemetryServerDialog(window, A, "TG 0")
    made.show()
    before = made.height()
    made.address.setText("https://metrics.example")
    made.login.setCurrentIndex(2)
    assert made.any_certificate.isVisible() and made.secret_label.text() == "Token:"
    assert made.login_note.text() == "" and made.height() >= before
    made.any_certificate.setChecked(True)
    assert made.settings()["any_certificate"] is True
    made.address.setText("http://metrics.example")
    assert made.settings()["any_certificate"] is False
    made.address.setText("ftp://metrics.example")
    made.name.setText("x")
    made.secret.setText("t")
    assert "not an address" in made._missing()
    made.close()


def test_a_stored_login_is_only_sent_when_it_was_typed(window, servers):
    made = TelemetryServerDialog(window, A, "TG 0", CENTRAL)
    assert made.windowTitle() == "Edit Telemetry Server"
    assert made.secret.placeholderText() == "Not changed" and "secret" not in made.settings()
    assert not made._needs_test()
    made.name.setText("other")
    assert not made._needs_test()
    made.user.setText("you")
    assert made._needs_test()
    made.login.setCurrentIndex(2)           # another kind of login needs its own
    assert made._missing() == "Give the token."


def test_an_older_netgen_can_not_send(tab, monkeypatch):
    said = []
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **_k: said.append(a[2]))
    tab.add_server()
    assert "older netgen" in said[0] and "Upgrade" in said[0]


@pytest.mark.parametrize("pressed", ["Install Telemetry…", "Let Mine Read netgen…", ""])
def test_a_telemetry_server_without_telemetry_here(tab, servers, monkeypatch, pressed):
    servers.set(A, "/api/telemetry/status", servers.answers[B, "", "/api/telemetry/status"].data)
    for server, token in ((A, "tok-a"), (B, "")):
        servers.set(server, "/api/telemetry/metrics_token",
                    {"server": server[7:13], "token": token})
    tab.refresh()
    until(lambda: not tab._asking)
    installs = []
    monkeypatch.setattr(tab, "install", lambda: installs.append(1))
    monkeypatch.setattr(QMessageBox, "exec_", lambda box: 0)
    monkeypatch.setattr(QMessageBox, "clickedButton", lambda box: next(
        (b for b in box.buttons() if b.text() == pressed), None))
    tab.server_button.click()

    def opened():
        return [w for w in QApplication.topLevelWidgets()
                if isinstance(w, ConnectDialog) and w.isVisible()]
    if pressed.startswith("Let"):
        until(opened)
        text = opened()[0].text.toPlainText()
        assert "targets: ['tgen-a:5050']" in text and "credentials: 'tok-a'" in text
        assert text.count("credentials") == 1 and "/metrics" in text
        assert opened()[0].client.count() == 2
        opened()[0].close()
    else:
        assert bool(installs) == bool(pressed) and not opened()


# ----------------------------------------------------- values, clients, the menu

VALUES = {"values": [
    {"name": f"switch_port_{name}", "labels": {"port": port}, "value": value, "rate": rate}
    for port, some in {
        "e10": [("up", 1, None), ("speed_bits_per_second", 4e11, None), ("in_packets_total", 5000, 1e6),
                ("in_bytes_total", 2e13, 5e9), ("out_discards_total", 7, 0), ("in_errors_total", 2, 0)],
        "e9": [("up", 1, None), ("out_packets_total", 9, 0), ("out_discards_total", 1200, 300.0)],
        "e11": [("up", 0, None)], "lo0": [("up", 1, None)]}.items()
    for name, value, rate in some] + [
    {"name": "switch_neighbor_info", "value": 1, "rate": None, "labels": {
        "port": "e10", "neighbor": "tgen-a.lab.example", "neighbor_port_name": "ens5"}},
    {"name": "switch_session_up", "labels": {"protocol": "BGP", "neighbor": "10.0.0.2"}, "value": 1},
    {"name": "switch_session_up", "labels": {"protocol": "BGP", "neighbor": "10.0.0.10"}, "value": 0}]}


def lines(page):
    """{first column: the others} of the lines that are shown"""
    return {page.table.item(r, 0).text(): [page.table.item(r, c).text()
                                           for c in range(1, page.table.columnCount())]
            for r in range(page.table.rowCount()) if not page.table.isRowHidden(r)}


def test_the_values_by_port_and_neighbour(window, servers):
    servers.set(A, "/api/telemetry/switches/s11/values", {"now": time.time(), "values": [
        {**row, "time": time.time() - 3} for row in VALUES["values"]]})
    made = ValuesWindow(window, A, "s11", "switch-a", "The switch doesn't have: Queues.")
    made.show()
    until(lambda: made._now)
    assert "BGP is down to 10.0.0.10. Packets are dropped now at e9. 2 of 3 ports up" in made.summary.text()
    assert "have: Queues" in made.summary.text()
    # What is up, in the order of the ports, without those inside of the switch.
    assert list(lines(made.ports)) == ["e9", "e10"]
    assert lines(made.ports)["e10"] == [
        "● Up", "400G", "tgen-a, ens5", "40 Gbit/s · 10 %", "—", "1 M", "—", "7", "2",
        tc.clock(time.time() - 3)]
    assert lines(made.ports)["e9"][7] == "1,200  +300/s"
    made.all_ports.setChecked(True)
    assert list(lines(made.ports)) == ["e9", "e10", "e11", "lo0"]
    made.all_ports.setChecked(False)
    made.filter.setText("e11")
    assert list(lines(made.ports)) == ["e11"], "one that is looked for is shown, down or not"
    made.filter.clear()
    assert [made.tabs.isTabVisible(n) for n in range(4)] == [True, True, False, True]
    assert made.tabs.tabText(1) == "Neighbours (2)"
    # The selected port keeps its details when new values come, also in another order.
    made.ports.table.sortItems(8, Qt.DescendingOrder)
    assert list(lines(made.ports)) == ["e9", "e10"], "the one with new drops comes first"
    made.ports.table.selectRow(1)
    assert made.ports.chosen() == "e10" and "20,000,000,000,000 (20 TB)" in made.details.text()
    made._now = None
    made.refresh()
    until(lambda: made._now)
    assert made.ports.chosen() == "e10" and "e10" in made.details.text()
    servers.set(A, "/api/telemetry/switches/s11/values", None, "no answer", 0)
    made.refresh()
    until(lambda: "from before" in made.status.text())
    assert list(lines(made.ports)) == ["e9", "e10"]


def test_all_values_by_their_name_in_the_database(window, servers):
    servers.set(A, "/api/telemetry/switches/s11/values", {"values": [
        {"name": "switch_port_in_packets_total", "labels": {"port": "e1"}, "value": 5000, "rate": 10.0},
        {"name": "switch_queue_dropped_packets_total", "labels": {"port": "e2", "queue": "3"},
         "value": 0, "rate": 0}]})
    made = ValuesWindow(window, A, "s11", "switch-a")
    made.show()
    until(lambda: made._now)
    page = made.everything
    assert len(lines(page)) == 2 and lines(made.queues) == {"e2": ["3", "—", "—", "0", "—", "—", "—"]}
    made.filter.setText("queue 3")
    assert list(lines(page)) == ["Queue dropped packets"]
    made.filter.clear()
    made.not_zero.setChecked(True)
    assert list(lines(page)) == ["Port in, packets"]


def test_no_values_at_all(window, servers):
    servers.set(A, "/api/telemetry/switches/s11/values", None, "the switch is not in the list", 404)
    made = ValuesWindow(window, A, "s11", "switch-a")
    made.show()
    until(lambda: made.status.text())
    assert made.status.text() == "The switch is not in the list." and not made._timer.signalsBlocked()
    made.show_view(GRAPH)
    assert not made.save_button.isEnabled() and not [p for p, *_ in servers.sent("GET") if "history" in p]


# ----------------------------------------------------- the values over time

HISTORY = "/api/telemetry/switches/s11/history"


def past(asked):
    """What the server says about the last minutes, whatever is asked for"""
    names, where, now = asked["names"].split(","), json.loads(asked["where"]), time.time() - 60
    step = 5 if int(asked["points"]) > 60 else 15
    end = now // step * step
    return tc.Answer({"step": step, "start": end - 20 * step, "end": end, "now": now, "mean": 30, "series": [
        {"name": row["name"], "labels": row["labels"], "points": [
            [end - n * step, (row["value"] if n > 3 else 1) if row["name"].endswith("_up")
             else row["rate"] if row["name"].endswith("_total") else row["value"]]
            for n in range(12, -1, -1)]}
        for row in VALUES["values"] if row["name"] in names and all(
            row["labels"].get(k) == v for k, v in where.items())]}, "", 200)


@pytest.fixture
def values(window, servers):
    now = time.time() - 60          # the clock of the server is behind
    servers.set(A, "/api/telemetry/switches/s11/values", {"now": now, "values": [
        {**row, "time": now - (300 if row["labels"].get("port") == "e9" else 3)}
        for row in VALUES["values"]]})
    servers.answers[A, "", HISTORY] = past
    made = ValuesWindow(window, A, "s11", "switch-a")
    made.show()
    until(lambda: made._now)
    yield made
    made.close()


def titles(made):
    return [one.what.title if isinstance(one.what, ts.Chart) else [s.name for s in one.what]
            for one in made.kind.charts.drawn]


def test_each_table_says_when_its_values_came(values):
    for page, key in ((values.ports, "e10"), (values.neighbors, "BGP"), (values.everything, "Port up")):
        header = [page.table.horizontalHeaderItem(c).text() for c in range(page.table.columnCount())]
        at = header.index("Time")
        assert abs(time.mktime(time.strptime(
            time.strftime("%Y-%m-%d ") + lines(page)[key][at - 1], "%Y-%m-%d %H:%M:%S"))
            - time.time() + 3) < 3 or key == "Port up"
    old = next(r for r in range(values.ports.table.rowCount()) if values.ports.key_at(r) == "e9")
    assert values.ports.table.item(old, 10).foreground().color().name() == color("warn", values)


def test_the_graph_of_all_ports_and_of_one(values, servers):
    values.show_view(GRAPH)
    until(lambda: values.kind.charts.drawn)
    assert titles(values) == ["Load in", "Drops", "Errors"]
    assert values.picker.isVisible() and not values.filter.isVisible()
    assert [values.picker.itemText(n) for n in range(values.picker.count())] == [
        "All ports", "e9", "e10   to tgen-a, ens5"]
    values.picker.setCurrentIndex(2)
    values.picker.activated.emit(2)
    until(lambda: titles(values) == ["Load in", "Packets in", "Drops and errors"])
    assert values.ports.chosen() == "e10", "the same one is selected in the table"
    assert "Rates are the mean of the last 30 seconds." in values.status.text()
    assert "The first one is from" in values.status.text()
    asked = [p for _s, p, _b in servers.sent("GET") if "history" in p]
    assert "e10" in asked[-1] and "minutes=15" in asked[-1]
    values.range.setCurrentIndex(values.range.findData(360))
    until(lambda: values._shown and values._shown[2] == 360)
    # A line that is selected in the table is the one of the graph.
    values.show_view(NOW)
    assert values.filter.isVisible() and not values.picker.isVisible()
    values.ports.table.selectRow(next(r for r in range(4) if values.ports.key_at(r) == "e9"))
    values.ports.table.cellDoubleClicked.emit(0, 0)
    assert values.view == GRAPH and values.picker.currentData() == "e9"
    until(lambda: "Packets out" in titles(values))


def test_the_pointer_shows_the_values_of_its_moment(values):
    values.show_view(GRAPH)
    until(lambda: values.kind.charts.drawn)
    drawn = values.kind.charts.drawn[0]
    at, said = drawn.said_at(drawn.drawing.plot[2])
    assert abs(at - time.time()) < 20, "on the clock of this computer"
    assert said == [(1, "40 Gbit/s", "e10")]
    assert drawn.said_at(2) == (None, [])
    QTest.mouseMove(drawn, QPoint(int(drawn.drawing.plot[2]) - 5, 60))
    drawn.pointer = drawn.drawing.plot[2]
    assert not drawn.grab().isNull()
    values.tabs.setCurrentWidget(values.kinds[1])
    until(lambda: titles(values) == [["BGP 10.0.0.2", "BGP 10.0.0.10"]])
    drawn = values.kind.charts.drawn[0]
    assert [s[1:] for s in drawn.said_at(drawn.drawing.plot[2])[1]] == [
        ("Up", "BGP 10.0.0.2"), ("Up", "BGP 10.0.0.10")]
    drawn.pointer = drawn.drawing.plot[2]
    assert not drawn.grab().isNull() and not values.picker.isVisible()


def test_the_values_over_time_as_a_table(values, servers):
    values.show_view(OVER_TIME)
    table = values.kind.times.table
    until(table.rowCount)

    def header():
        return [table.horizontalHeaderItem(c).text() for c in range(table.columnCount())]
    assert header()[:4] == ["Time", "Port", "In", "Packets/s in"]
    assert table.rowCount() == 13 * 2 and table.item(0, 1).text() == "e9"
    assert "points=60" in [p for _s, p, _b in servers.sent("GET") if "history" in p][-1]
    values.picker.setCurrentIndex(values.picker.findData("e10"))
    values.picker.activated.emit(2)
    until(lambda: "Port" not in header())
    assert table.item(0, 1).text() == "40 Gbit/s" and table.rowCount() == 13
    values.tabs.setCurrentWidget(values.kinds[1])
    table = values.kind.times.table
    until(table.rowCount)
    assert header() == ["Since", "Neighbour", "State", "For"]
    assert [table.item(r, 2).text() for r in range(3)] == ["● Up", "● Up", "■ Down"]
    values.tabs.setCurrentWidget(values.kinds[3])
    table = values.kind.times.table
    until(table.rowCount)
    assert header() == ["Time", "Port in, bytes"], "it comes from one port only"
    values.what.setCurrentIndex(values.what.findData("switch_port_out_discards_total"))
    values.what.activated.emit(0)
    until(lambda: "Where" in header())
    assert header() == ["Time", "Where", "Port out, discards"] and table.item(0, 1).text() == "e9"


def test_a_column_takes_the_room_that_is_left_but_keeps_its_own(qapp):
    page = Page([("Port", 100), ("Connected to", 180), ("Drops", 120)], 1, "")
    page.show()
    width = {}
    for size in (900, 330):
        page.resize(size, 200)
        QApplication.processEvents()
        width[size] = page.table.columnWidth(1)
    assert width[900] > 600
    assert width[330] == 180, "its text stays, the table scrolls sideways"
    page.resize(900, 200)
    QApplication.processEvents()
    page.table.setColumnWidth(0, 300)
    assert page.table.columnWidth(1) == page.table.viewport().width() - 420
    page.close()


def test_new_charts_are_below_each_other_at_once(qapp):
    """Not only after the next round of events: they were painted over each other."""
    charts = Charts()
    charts.resize(700, 300)
    charts.show()
    QApplication.processEvents()
    made = ts.Chart("Load in", "bit/s", [ts.Line("e1", [(1.0, 1.0), (2.0, 2.0)])])
    charts.show_all([made] * 4, ts.History(1.0, 3.0, 1.0, []))
    places = [d.geometry() for d in charts.drawn]
    assert all(a.bottom() < b.top() for a, b in zip(places, places[1:]))
    charts.close()


def test_all_values_are_chosen_in_two_short_lists(values):
    """First which one, then where. In one list it was as wide as the screen."""
    values.tabs.setCurrentWidget(values.kinds[3])
    assert values.what.isHidden() and values.picker.isHidden()
    values.show_view(GRAPH)
    assert values.what.isVisible() and values.picker.isVisible()
    what = [values.what.itemText(n) for n in range(values.what.count())]
    assert what == sorted(set(what)) and "Port up" in what and "Neighbour" not in what
    until(lambda: values.kind.charts.drawn)
    values.what.setCurrentIndex(what.index("Port up"))
    values.what.activated.emit(0)
    assert [values.picker.itemText(n) for n in range(values.picker.count())] == [
        "All 4", "e9", "e10", "e11", "lo0"]
    until(lambda: titles(values) == [["e9", "e10", "e11", "lo0"]])
    values.picker.setCurrentIndex(3)
    values.picker.activated.emit(3)
    until(lambda: titles(values) == [["e11"]])
    row = next(r for r in range(values.everything.table.rowCount())
               if values.everything.table.item(r, 5).text() == "switch_port_speed_bits_per_second")
    values.show_view(NOW)
    values.everything.table.selectRow(row)
    values.show_view(GRAPH)
    assert values.what.currentText() == "Port speed" and values.picker.currentText() == "e10"
    until(lambda: titles(values) == ["Port speed"])
    # A name is not something over time: the graph stays with what it had.
    row = next(r for r in range(values.everything.table.rowCount())
               if values.everything.table.item(r, 5).text() == "switch_neighbor_info")
    values.show_view(NOW)
    values.everything.table.selectRow(row)
    assert values.everything.table.item(row, 1).text() == "e10 to tgen-a, ens5"
    assert "neighbor: tgen-a.lab.example" in values.everything.table.item(row, 1).toolTip()
    values.show_view(GRAPH)
    assert values.what.currentText() == "Port speed"


def test_a_long_list_stays_small(qapp):
    made = Choice(300)
    made.fill([(f"entry {n} " + "long " * 60, str(n)) for n in range(200)], "7")
    made.resize(300, 26)
    made.show()
    made.showPopup()
    QApplication.processEvents()
    popup = made.view().window()
    assert made.currentData() == "7" and popup.width() <= 340 and popup.height() < 600
    assert not made.style().styleHint(QStyle.SH_ComboBox_Popup, QStyleOptionComboBox(), made), \
        "that of macOS takes no size"
    assert made.itemData(7, Qt.ToolTipRole).startswith("entry 7 long")
    made.hidePopup()
    made.close()


@pytest.mark.parametrize("answer, word", [
    (tc.Answer({"error": "The requested URL was not found on the server."}, "x", 404), "Upgrade it: Install"),
    (tc.Answer(None, "the server does not answer", 0), "The server does not answer."),
    (tc.Answer({"step": 5, "start": 0, "end": 900, "now": 900, "series": []}, "", 200),
     "Nothing was received in the last 15 minutes.")])
def test_no_values_over_time(values, servers, tmp_path, monkeypatch, answer, word):
    servers.answers[A, "", HISTORY] = answer
    values.show_view(GRAPH)
    until(lambda: word in values.kind.charts.message.text())
    assert values.kind.charts.message.isVisible() and not values.kind.charts.drawn
    values.show_view(OVER_TIME)
    until(lambda: word in values.kind.times.empty._label.text())
    if answer.error:
        told = []
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_k: (
            str(tmp_path / "x.html"), "Web page with charts (*.html)"))
        monkeypatch.setattr(QMessageBox, "warning", lambda *a, **_k: told.append(a[2]))
        values.save()
        until(lambda: told)
        assert word in told[0] and not list(tmp_path.iterdir()) and values.save_button.isEnabled()


@pytest.mark.parametrize("name, kind, written", [
    ("report.html", "Web page with charts (*.html)", "report.html"),
    ("report", "Web page with charts (*.html)", "report.html"),
    ("report", "Table for Excel (*.csv)", "report.csv"),
    ("report.csv", "Web page with charts (*.html)", "report.csv")])
def test_the_report_of_a_switch(values, tmp_path, monkeypatch, name, kind, written):
    asked = []
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **_k: (
        asked.append(a), (str(tmp_path / name), kind))[1])
    values.range.setCurrentIndex(values.range.findData(60))
    values.save_button.click()
    values._answered(tc.Answer(values._said, "", 200), None)
    assert not values.save_button.isEnabled(), "new values come while the report is made"
    until(lambda: values.status.text().startswith("Saved"))
    assert values.save_button.isEnabled()
    assert asked[0][1] == "Report of the last 1 hour" and "netgen-telemetry-switch-a-" in asked[0][2]
    assert values.status.text() == f"Saved: {tmp_path / written}"
    text = (tmp_path / written).read_text(encoding="utf-8")
    if written.endswith("html"):
        assert "<svg" in text and "Telemetry of switch-a" in text and "tgen-a" in text
    else:
        assert text.startswith("\ufeffTime,Port,") and "Port in, load" in text and "lo0" not in text


def test_the_report_when_only_its_kind_was_changed(values, tmp_path, monkeypatch):
    """The window of some systems leaves the name as it was."""
    (tmp_path / "Downloads").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **_k: (a[2], "Table for Excel (*.csv)"))
    values.save()
    until(lambda: values.status.text().startswith("Saved"))
    assert [p.suffix for p in (tmp_path / "Downloads").iterdir()] == [".csv"]


def test_a_report_that_can_not_be_written(values, tmp_path, monkeypatch):
    told = []
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_k: (
        str(tmp_path / "nowhere" / "x.html"), ""))
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **_k: told.append(a[2]))
    values.save()
    until(lambda: told)
    assert told == ["The report could not be saved. No such file or directory."]


def test_the_dashboard_file_has_no_login(window, tmp_path, monkeypatch):
    path = tmp_path / "board.json"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_k: (str(path), ""))
    monkeypatch.setattr(QMessageBox, "information", lambda *_a, **_k: None)
    made = ConnectDialog(window, "http://tgen-a:9090", {"user": "netgen", "password": "db-Secret-2"})
    made.show()
    made.save()
    assert json.loads(path.read_text())["panels"]
    assert "db-Secret-2" not in path.read_text() and "tgen-a" not in path.read_text()
    assert made.fields["Password"].text() == "db-Secret-2"


def test_a_file_that_can_not_be_saved(window, tmp_path, monkeypatch):
    said = []
    monkeypatch.setattr(QFileDialog, "getSaveFileName",
                        lambda *_a, **_k: (os.path.join(str(tmp_path), "no", "x.json"), ""))
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **_k: said.append(a[2]))
    ConnectDialog(window, "http://x", {"user": "u", "password": "p"}).save()
    assert "could not be saved" in said[0]


def test_settings_for_each_client(window, tmp_path, monkeypatch):
    made = ConnectDialog(window, "http://tgen-a:9090", {"user": "netgen", "password": "db-Secret-2"},
                         stopped=True)
    made.show()
    assert "it answers after Start" in made.note.text()
    assert not made.text.isVisible() and made.fields["Address"].isVisible()
    monkeypatch.setattr(QMessageBox, "information", lambda *_a, **_k: None)
    for key, words in (("prometheus", ("/federate", "honor_labels", "password: 'db-Secret-2'")),
                       ("telegraf", ("inputs.prometheus", "/federate?match[]=%7Bjob", '"db-Secret-2"')),
                       ("other", ("curl -G -u 'netgen:db-Secret-2'", "/api/v1/query"))):
        made.client.setCurrentIndex(made.client.findData(key))
        text = made.text.toPlainText()
        assert made.text.isVisible() and all(w in text for w in words), key
        made.copy_button.click()
        assert QApplication.clipboard().text() == text
        assert made.save_button.isVisible() == (key != "other")
        if key == "other":
            continue
        path = tmp_path / key
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, _p=path, **_k: (str(_p), ""))
        made.save()
        assert path.read_text() == text
        assert path.stat().st_mode & 0o077 == 0, "a password is in it"
    made.close()
