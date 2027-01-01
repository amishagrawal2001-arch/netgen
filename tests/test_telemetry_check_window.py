"""The Telemetry Check and the speed test in the client."""
import threading
import time

import pytest
from PyQt5.QtCore import QEvent
from PyQt5.QtWidgets import QApplication, QFileDialog

from tests.test_telemetry_windows import (  # noqa: F401
    A, B, lldp, servers, stream, switch, tab, until, window,
)
from utils import telemetry_check_client as cc
from utils import telemetry_client as tc
from widgets.telemetry_check_window import CheckWindow, SpeedWindow
from widgets.telemetry_values_window import ValuesWindow

NOW = 1_800_000_000.0
PATH = "/api/telemetry/switches/id-switch-a/check"


def row(key, name, result="Same", level="ok", reported="10", note=""):
    return {"key": key, "name": name, "expected": "10 packets", "reported": reported, "result": result,
            "level": level, "note": note}


SAID = {"state": "ready", "level": "bad", "text": "1 of 2 checks failed: Complete.", "software": "7.2",
        "rows": [row("count_in", "Right count, in"),
                 row("complete", "Complete", "2 missing, at 41 s and 46 s", "bad", "58", "Port <p1>.")],
        "notes": ["Other streams ran."], "runs": False}


def kept(ended, test="old one", software="7.1", **more):
    return {**SAID, "ended": ended, "test": test, "software": software, "level": "ok",
            "text": "The telemetry of switch-a passed all 2 checks.",
            "rows": [row("count_in", "Right count, in"), row("complete", "Complete", "All came")], **more}


@pytest.fixture
def check(tab, servers):  # noqa: F811
    switch_a = next(s for s in servers.answers[A, "", "/api/telemetry/status"].data["switches"]
                    if s["name"] == "switch-a")
    path = cc.check_path(switch_a["id"])

    def made(tests=(stream(),), results=(), said=SAID, sessions=()):
        servers.set(A, "/api/telemetry/tests", {
            "server": "tgen-a", "neighbors": {}, "tests": list(tests)})
        servers.set(B, "/api/telemetry/tests", {"server": "tgen-b", "neighbors": {}, "tests": []})
        servers.set(A, path, {"results": list(results), "speeds": [], "sessions": list(sessions),
                              "asks_for_sessions": True, "now": NOW}, method="GET")
        servers.set(A, path, said, method="POST")
        one = CheckWindow(tab.main_window, tab, switch_a)
        one.show()
        return one
    made.path = path
    return made


def cells(window):  # noqa: F811
    table = window.table
    return [[table.item(r, c).text().replace("\u00a0", " ") for c in range(table.columnCount())] for r in range(table.rowCount())]


def heads(window):  # noqa: F811
    return [window.table.horizontalHeaderItem(c).text() for c in range(window.table.columnCount())]


def test_the_result(check, servers, tmp_path, monkeypatch):  # noqa: F811
    made = check()
    until(lambda: made._shown)
    assert made.windowTitle() == "Telemetry Check: switch-a"
    assert made.verdict.text() == SAID["text"]
    assert heads(made) == ["Check", "What netgen did or expects", "What the switch reported", "Result"]
    assert cells(made) == [["Right count, in", "10 packets", "10", "✓ Same"],
                           ["Complete", "10 packets", "58", "■ 2 missing, at 41 s and 46 s"]]
    assert not made.compare.isVisible(), "there is no result of before"
    assert "Port &lt;p1&gt;." in made.facts.text() and "7.2" in made.facts.text()
    (sent,) = [b for _s, p, b in servers.sent("POST") if p == check.path]
    assert sent["title"] == 'Stream "storage", 10 minutes'
    assert sent["streams"][0]["sent"] == 1000000 and "frame_size" in sent["streams"][0]
    made.copy()
    assert "Complete: 10 packets; reported: 58; ■ 2 missing" in QApplication.clipboard().text()
    path = tmp_path / "check.html"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_k: (str(path), ""))
    made.save()
    text = path.read_text(encoding="utf-8")
    assert "2 missing" in text and "<p1>" not in text and "Port &lt;p1&gt;" in text
    assert made.table.height() > 60 and made.grab()


def test_the_last_time_is_next_to_it(check):
    this = kept(NOW - 100.5, 'Stream "storage", 10 minutes')     # the same test, checked before
    made = check(results=[this, kept(NOW - 86400), kept(NOW - 2 * 86400, software="6.9")])
    until(lambda: made._shown)
    assert heads(made)[-1] == "Last time"
    assert [line[-1] for line in cells(made)] == ["✓ Same", "✓ All came"]
    assert made.compare.isVisible() and made.compare_box.count() == 3, "not with itself"
    assert "software 7.1: old one" in made.compare_box.currentText()
    made.compare_box.setCurrentIndex(1)
    made.compare_box.activated.emit(1)
    made.look()
    until(lambda: not made._asking)
    assert "6.9" in made.compare_box.currentText(), "it stays as it was chosen"
    made.compare_box.activated.emit(2)
    assert heads(made)[-1] == "Result" and made.compare_box.currentText() == "Don't compare"
    made.copy()
    assert "last time" not in QApplication.clipboard().text().lower()


def test_results_of_before_can_be_looked_at(check, servers):  # noqa: F811
    made = check(tests=(), results=[kept(NOW - 2 * 86400, "second"), kept(NOW - 3 * 86400, "first")])
    until(lambda: made._shown)
    assert made.test_box.count() == 2 and made._shown["title"] == "second"
    assert not [p for _s, p, _b in servers.sent("POST") if p == check.path], "it is not counted again"
    assert "first" in made.compare_box.currentText()
    made.test_box.setCurrentIndex(1)
    made.test_box.activated.emit(1)
    assert made._shown["title"] == "first" and heads(made)[-1] == "Result", "none is before it"
    made.look()
    until(lambda: not made._asking)
    assert made._shown["title"] == "first"


def test_it_begins_with_a_test_at_this_switch(check, servers):  # noqa: F811
    made = check(tests=(stream(ended_ago=5, port="ens9", to_port="ens9", name="elsewhere", id="2"),
                        stream(began_ago=5000, ended_ago=3000)))
    until(lambda: made._shown)
    assert "elsewhere" in made._shown["title"]
    made.close()
    servers.set(A, "/api/telemetry/tests", {
        **servers.answers[A, "", "/api/telemetry/tests"].data,
        "neighbors": {"ens5": [{**lldp("switch-a", "198.51.100.11"), "sys_descr": "version 7.2"}]}})
    from widgets import telemetry_check_window as module
    made = module.CheckWindow(made._tab.main_window, made._tab, made.switch)
    until(lambda: made._shown)
    assert "storage" in made._shown["title"]
    assert servers.sent("POST")[-1][2]["about"] == "version 7.2"


def test_an_older_server(check, servers):  # noqa: F811
    made = check()
    old = ({"error": "The requested URL was not found on the server."}, "x", 404)
    for method in ("GET", "POST"):
        servers.set(A, check.path, *old, method=method)
    made.look()
    until(lambda: "too old for this check" in made.verdict.text())
    assert not made.save_button.isEnabled() and not made.table.isVisible()


def test_nothing_to_check(check):
    made = check(tests=())
    until(lambda: "No test in the last 24 hours" in made.verdict.text())
    made = check(said={"state": "ready", "rows": [], "level": "", "text": "This test went elsewhere."})
    until(lambda: made._shown)
    assert made.verdict.text() == "This test went elsewhere." and not made.table.isVisible()


def test_the_button(tab, servers):  # noqa: F811
    assert not tab.check_button.isEnabled()
    place = next(r for r in range(tab.table.rowCount()) if any(
        tab.table.item(r, c) and tab.table.item(r, c).text() == "switch-a" for c in range(4)))
    tab.table.selectRow(place)
    assert tab.check_button.isEnabled()
    def shown(kind):
        return [w for w in QApplication.topLevelWidgets() if isinstance(w, kind) and w.isVisible()]
    # A second click brings the same window to the front.
    for button, kind in ((tab.check_button, CheckWindow), (tab.values_button, ValuesWindow)):
        before = shown(kind)
        button.click()
        new, = [w for w in shown(kind) if w not in before]
        button.click()
        assert [w for w in shown(kind) if w not in before] == [new]
        new.reject()
        QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        button.click()
        again, = [w for w in shown(kind) if w not in before]
        again.reject()


# --------------------------------------------------------------- how fast it is

MINE = {"device": "d1", "device_id": "1", "neighbor": "198.51.100.1", "up": True,
        "own": ["198.51.100.20", "10.0.0.1"]}
THERE = {"neighbor": "198.51.100.20", "up": True}


@pytest.mark.parametrize("there, mine, wanted", [
    ([THERE], [MINE], [("198.51.100.1", True)]),
    ([{**THERE, "up": False}], [MINE], []), ([THERE], [{**MINE, "up": False}], []),
    ([{"neighbor": "198.51.100.77", "up": True}], [MINE], []),
    ([THERE], [MINE, {**MINE, "neighbor": "198.51.100.5"}],
     [("198.51.100.1", False), ("198.51.100.5", False)])])
def test_which_sessions_it_can_be(there, mine, wanted):
    assert [(s.neighbor, s.only) for s in cc.sessions_with(there, {A: mine})] == wanted


class Lab:
    """Two servers whose clocks differ, and a switch that needs `takes` seconds"""
    WATCH = "/api/telemetry/watches/w1"

    def __init__(self, servers, path, takes=0.2, ahead=0.0, off=7.0, **first):  # noqa: F811
        self.at, self.takes, self.events, self.results = None, takes, [], []
        self.first = {"state": "ready", "text": "", "every": 0, **first}
        here, there = (lambda: time.time() + ahead), (lambda: time.time() + off)
        answer = tc.Answer

        def watch(_body):
            events = [{"at": here() - 5, "up": True}]
            if self.at and time.time() > self.at + takes:
                events.append({"at": self.at + takes + ahead, "up": False})
            return answer({**self.first, "events": events if self.first["state"] == "ready" else [],
                           "now": here(), "watch": "w1"}, "", 200)

        def down(body):
            self.asked, self.at = body, time.time()
            return answer({"from": there(), "to": there(), "back": there(), "now": there()}, "", 200)

        def result(body):
            self.results.append(body)
            return answer({"row": row("fast", "Fast enough", "In time", reported="Reported after 0.20 s"),
                           "seconds": 0.2}, "", 200)
        servers.answers[A, "POST", path.replace("/check", "/watches")] = lambda _b: answer(
            {"watch": "w1", "state": "starts"}, "", 200)
        servers.answers[A, "", self.WATCH] = watch
        servers.answers[A, "", "/api/telemetry/clock"] = lambda _b: answer({"now": here()}, "", 200)
        servers.answers[B, "", "/api/telemetry/clock"] = lambda _b: answer({"now": there()}, "", 200)
        servers.answers[B, "", "/api/telemetry/sessions/break"] = down
        servers.answers[A, "", self.WATCH + "/result"] = result


ONE = cc.Session(B, "d1", "1", "198.51.100.1", "198.51.100.20", True)


def speed(one=ONE, limit=1.0, **more):
    said = []
    result = cc.speed_test(A, "id-switch-a", one, limit, "", "", said.append, wait=0.02, **more)
    return result, said


def test_the_clocks_of_two_servers(servers):  # noqa: F811
    path = cc.check_path("id-switch-a")
    lab = Lab(servers, path, off=7200.0, ahead=-3.0)
    result, said = speed()
    (sent,) = lab.results
    assert abs(sent["from"] - (lab.at - 3)) < 0.05 and sent["exact"] < 0.1, "by the collector's clock"
    assert lab.asked == {"device_id": "1", "neighbor": "198.51.100.1", "seconds": 3.0}
    assert "Compares the clocks of the two servers…" in said and result["row"]["result"] == "In time"
    assert servers.calls[-1][:3] == (A, "DELETE", Lab.WATCH), "the switch is left alone again"


def test_a_switch_that_is_asked_every_five_seconds(servers):  # noqa: F811
    lab = Lab(servers, cc.check_path("id-switch-a"), every=5)
    speed()
    assert lab.asked["seconds"] == 15


@pytest.mark.parametrize("first, word", [
    ({"state": "failed", "text": "The switch refused the login."}, "refused the login"),
    ({"state": "ended", "text": ""}, "did not answer in time")])
def test_a_switch_that_can_not_be_watched(servers, first, word):  # noqa: F811
    lab = Lab(servers, cc.check_path("id-switch-a"), **first)
    with pytest.raises(cc.NotDone, match=word):
        speed()
    assert lab.at is None, "BGP was not touched"
    assert servers.calls[-1][1] == "DELETE"


def test_it_is_closed_before_bgp_goes_down(servers):  # noqa: F811
    lab = Lab(servers, cc.check_path("id-switch-a"))
    with pytest.raises(cc.Stopped):
        speed(stopped=lambda: True)
    assert lab.at is None and servers.calls[-1][1] == "DELETE"


def test_the_speed_window(check, servers):  # noqa: F811
    made = check(sessions=[THERE])
    until(lambda: made._shown)
    lab = Lab(servers, check.path)
    servers.set(A, "/api/telemetry/sessions", {"sessions": []})
    servers.set(B, "/api/telemetry/sessions", {"sessions": [MINE]})
    made.speed_button.click()
    (speed_window,) = made.findChildren(SpeedWindow)
    until(lambda: speed_window.start_button.isEnabled())
    assert speed_window.session_box.currentText() == "d1 on TG 1, 198.51.100.20 to 198.51.100.1"
    before = len(servers.calls)
    bgp = {"state": "Active"}
    servers.answers[B, "", "/api/bgp/status/1"] = lambda _b: tc.Answer(
        {"neighbors": [{"neighbor_ip": "198.51.100.1", **bgp}]}, "", 200)
    speed_window.limit.setValue(0.5)
    speed_window.start_button.click()
    assert not speed_window.start_button.isEnabled() and speed_window.bar.isVisible()
    until(lambda: "Waits until BGP is up again" in speed_window.status.text())
    assert speed_window.start_button.isEnabled()
    bgp["state"] = "Established"
    until(lambda: "BGP is up again." in speed_window.status.text())
    assert speed_window.status.text().startswith("✓ In time: reported after 0.20 s.")
    assert lab.results[0]["limit"] == 0.5 and lab.results[0]["device"] == "d1"
    assert [p for _s, _m, p, _b in servers.calls[before:] if p == check.path], "the check has it now"


@pytest.mark.parametrize("sessions, more, word", [
    ((), {"asks_for_sessions": False}, "is not asked for its neighbours"),
    ((), {}, "no BGP neighbour that is up"),
    (({"neighbor": "198.51.100.77", "up": True},), {}, "None of the 1 BGP neighbours")])
def test_no_session_to_take_down(check, servers, sessions, more, word):  # noqa: F811
    made = check(sessions=sessions)
    until(lambda: made._shown)
    data = servers.answers[A, "GET", check.path].data
    data.update(more)
    servers.set(A, "/api/telemetry/sessions", {"sessions": [MINE]})
    servers.set(B, "/api/telemetry/sessions", {"error": "The requested URL was not found"}, "x", 404)
    made.test_speed()
    (speed_window,) = made.findChildren(SpeedWindow)
    until(lambda: word in speed_window.status.text())
    assert "TG 1 needs a newer netgen for this" in speed_window.status.text()
    assert not speed_window.start_button.isEnabled()


def test_a_device_with_two_neighbors(check, servers):  # noqa: F811
    made = check(sessions=[THERE])
    until(lambda: made._shown)
    servers.set(A, "/api/telemetry/sessions", {"sessions": [MINE, {**MINE, "neighbor": "198.51.100.5"}]})
    servers.set(B, "/api/telemetry/sessions", {"sessions": []})
    made.test_speed()
    (speed_window,) = made.findChildren(SpeedWindow)
    until(lambda: "more than one BGP neighbour" in speed_window.status.text())
    speed_window.session_box.setCurrentIndex(1)
    assert "198.51.100.5?" in speed_window.status.text()


@pytest.mark.parametrize("both", [False, True])
def test_closing_it_stops_the_test(check, servers, both):  # noqa: F811
    made = check(sessions=[THERE])
    until(lambda: made._shown)
    lab = Lab(servers, check.path, takes=9)
    servers.set(A, "/api/telemetry/sessions", {"sessions": [MINE]})
    servers.set(B, "/api/telemetry/sessions", {"sessions": []})
    servers.answers[A, "", "/api/telemetry/sessions/break"] = \
        servers.answers[B, "", "/api/telemetry/sessions/break"]
    made.test_speed()
    (speed_window,) = made.findChildren(SpeedWindow)
    until(lambda: speed_window.start_button.isEnabled())
    speed_window.start_button.click()
    until(lambda: lab.at)
    (made if both else speed_window).reject()
    until(lambda: any(m == "DELETE" for _s, m, _p, _b in servers.calls))
    assert not lab.results
    assert threading.active_count() < 50
