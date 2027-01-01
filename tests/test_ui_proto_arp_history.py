"""Refresh ARP, State History and the table after Reset Interface: nothing of
the Devices tab waits for a server in the window."""
import pytest

pytest.importorskip("PyQt5")
from tests.devices_window import run_devices  # noqa: E402

HELP = '''
from utils import devices_tab_background as background
d.dhcp_handler.refresh_dhcp_status = lambda *a, **k: None     # tells in the status bar too
def bar():
    return w.statusBar().currentMessage()
def over():
    ok = wait(lambda: not background.busy()); pump(.1); return ok
def slow(answer, seconds=.6):
    def said(_r):
        time.sleep(seconds); return answer
    return said
def tip(id):
    return cell(id, d.COL["Status"]).toolTip()
CHECK = "/api/arp/monitor/force-check"
def checks():
    return [len(posts(s, CHECK)) for s in SERVERS]
'''
TWO = '''
has(SERVERS[0], row("a1", arp_ipv4_resolved=1, arp_ipv6_resolved=1, arp_gateway_resolved=1), row("a2"))
has(SERVERS[1], row("b3", arp_ipv4_resolved=1, arp_ipv6_resolved=1, arp_gateway_resolved=1))
'''


def test_refresh_arp_asks_each_server_for_its_own_devices():
    out = run_devices(HELP + '''
pump(.5)
for s in SERVERS:
    s.answers[("POST", CHECK)] = slow({"status": "ok"}); s.asked.clear()
for id in ("a1", "b3"):
    d.set_status_icon(line(id), resolved=False, status_text="old", device_status="Running")
d.devices_table.setSelectionMode(d.devices_table.MultiSelection)
d.devices_table.clearSelection()
for id in ("a1", "b3"):
    d.devices_table.selectRow(line(id))
IN_WINDOW.clear()
start = time.monotonic(); d.arp_button.click()
say(took=time.monotonic() - start, bar=bar(), off=not d.arp_button.isEnabled())
d.devices_table.sortItems(0, 1)         # the rows move meanwhile
over()
say(all=time.monotonic() - start, checks=checks(), tips=[tip("a1"), tip("b3")], on=d.arp_button.isEnabled(),
    after=bar(), waited=IN_WINDOW)
''', TWO)
    assert out["took"] < .3 and out["all"] < 1.2 and out["waited"] == []
    assert "2 devices" in out["bar"] and out["after"] == "ARP of 2 devices checked." and out["off"] and out["on"]
    assert out["checks"] == [1, 1] and out["tips"] == ["ARP resolved", "ARP resolved"]


def test_refresh_arp_tells_that_there_was_no_fresh_check():
    out = run_devices(HELP + '''
SERVERS[0].answers[("POST", CHECK)] = (500, {"error": "the monitor is off"})
select("a1"); d.arp_button.click(); over()
say(bar=bar(), tip=tip("a1"))
''', TWO)
    assert out["bar"] == ("No fresh ARP check for TG 0: the monitor is off. "
                          "Shown for TG 0 is the last known state.")
    assert out["tip"] == "ARP resolved"


def test_refresh_arp_tells_which_server_it_did_not_reach():
    out = run_devices(HELP + '''
pump(.5)
SERVERS[0].answers[("POST", CHECK)] = (500, {"error": "no pinger"})
SERVERS[1].http.shutdown(); SERVERS[1].http.server_close()
d.devices_table.selectAll(); d.arp_button.click(); over()
say(bar=bar(), tips=[tip("a1"), tip("b3")])
''', TWO)
    assert out["tips"] == ["ARP resolved", "Server unreachable"]
    assert out["bar"] == ("No fresh ARP check for TG 0: no pinger; TG 1: could not reach the server. "
                          "Shown for TG 0 is the last known state.")


def test_the_state_history_opens_before_the_server_answers():
    out = run_devices(HELP + '''
import gc
H = f"{DEVICES}/a1/history/"
SERVERS[0].answers[H + "bgp"] = slow({"history": [{"timestamp": "2026-01-02T03:04:05", "state": "Up", "detail": {"n": 1}}]})
SERVERS[0].answers[H + "ospf"] = slow((500, {"error": "no such table"}))
SERVERS[0].answers[H + "isis"] = slow({"history": []})
def shown(n):
    return rows(box._tabs.widget(n)._history_table)
IN_WINDOW.clear()
start = time.monotonic()
box = _tab._DeviceStateHistoryDialog(d, SERVERS[0].url, "a1", "a1"); box.show()
say(took=time.monotonic() - start, first=shown(0))
for n in (1, 2):
    box._tabs.setCurrentIndex(n)
over()
say(bgp=shown(0), ospf=shown(1), isis=shown(2))
box._refresh_current_tab(); box.close(); box.deleteLater(); del box; gc.collect(); pump(1)
say(waited=IN_WINDOW, alive=True)
''', TWO)
    assert out["took"] < .3 and out["waited"] == [] and out["alive"]
    assert out["first"] == [["Loading…", "", ""]]
    assert out["bgp"] == [["2026-01-02 03:04:05", "Up", '{"n":1}']]
    assert "no such table" in out["ospf"][0][0] and "no transitions" in out["isis"][0][0]


def test_the_table_after_reset_interface_waits_for_no_server():
    """Each row asked for a device without an id, and the window's events ran
    in between: a second rebuild could begin inside the first."""
    out = run_devices(HELP + '''
pump(.5)
for s in SERVERS:
    s.answers[f"{DEVICES}/"] = slow((404, {})); s.asked.clear()
start = time.monotonic(); d.populate_device_table()
say(took=time.monotonic() - start, here=sorted(r[0] for r in rows(d.devices_table)))
wait(lambda: tip("a1") == "ARP resolved")
say(asked=[p for s in SERVERS for _, p, _ in s.asked if p == f"{DEVICES}/"], tip=tip("a1"))
''', TWO)
    assert out["took"] < .4 and out["asked"] == []
    assert out["here"] == ["a1", "a2", "b3"] and out["tip"] == "ARP resolved"
