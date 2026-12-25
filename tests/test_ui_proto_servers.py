"""Two servers: the state of a device comes from its own server, whichever is
selected, and the live events of both are followed."""
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("PyQt5")
from PyQt5.QtCore import QCoreApplication, QObject  # noqa: E402
from tests.devices_window import run_devices  # noqa: E402
from utils.device_db_snapshot import (  # noqa: E402
    FOUND, PENDING, DeviceDbSnapshot, _SnapshotWorker)

HELP = '''
LIST = "/api/device/database/devices"
def states():
    return {r[0]: d.bgp_table.item(n, 1).toolTip() for n, r in enumerate(rows(d.bgp_table)) if r[3].count(".")}
def fetches(server):
    return sum(1 for _m, p, _b in server.asked if p == LIST)
def pick(n):
    w.server_tree.clearSelection(); w.server_tree.topLevelItem(n).setSelected(True); w.server_url = SERVERS[n].url
'''
TWO = '''
def up(id, state="Established"):
    return row(id, bgp_config=BGP, protocols=["BGP"], status="Running",
               bgp_ipv4_state=state, bgp_ipv4_established=int(state == "Established"))
has(SERVERS[0], up("a1")); has(SERVERS[1], up("b2"))
'''
LIVE = '''
import queue
class Live:
    def __init__(self):
        self.readers = []
    def __call__(self, h):
        mine = queue.Queue(); self.readers.append(mine)
        h.send_response(200); h.send_header("Content-Type", "text/event-stream"); h.end_headers()
        try:
            while True:
                try:
                    kind = mine.get(timeout=.2)
                except queue.Empty:
                    kind = "heartbeat"
                h.wfile.write(f"event: {kind}\\ndata: {{}}\\n\\n".encode()); h.wfile.flush()
        except OSError:
            self.readers.remove(mine); return {}
    def emit(self):
        for one in list(self.readers):
            one.put("state_transition")
EVENTS = [Live(), Live()]
for s, one in zip(SERVERS, EVENTS):
    s.answers["/api/events/stream"] = one
'''


@pytest.mark.parametrize("selected", [0, 1])
def test_the_state_comes_from_the_devices_own_server(selected):
    out = run_devices(HELP + f'''
pick({selected}); w.server_tree.clearSelection()
d.update_bgp_table(); wait(lambda: not d.device_db_snapshot.is_fetching()); pump(.2)
say(before=states())
has(SERVERS[1], up("b2", "Idle"))
d.device_db_snapshot.refresh_after_write("bgp", d.update_bgp_table)
wait(lambda: not d.device_db_snapshot.is_fetching()); pump(.2)
say(after=states(), waited=IN_WINDOW)
''', TWO)
    assert set(out["before"]) == {"a1", "b2"}
    assert out["before"]["a1"] == out["before"]["b2"] and "stablished" in out["before"]["a1"]
    assert out["after"]["a1"] == out["before"]["a1"] and "Idle" in out["after"]["b2"]
    assert out["waited"] == []


def test_a_silent_server_does_not_hold_up_the_state_of_the_others():
    out = run_devices(HELP + '''
pick(0); w.server_tree.clearSelection()
wait(lambda: not d.device_db_snapshot.is_fetching()); pump(.3)
has(SERVERS[0], up("a1", "Idle"))
late = SERVERS[1].answers[LIST]
def silent(_h):
    time.sleep(3); return late
SERVERS[1].answers[LIST] = silent
for s in SERVERS:
    s.asked.clear()
start = time.monotonic(); d.device_db_snapshot.refresh_after_write("bgp", d.update_bgp_table)
wait(lambda: "Idle" in states()["a1"]); took = time.monotonic() - start
say(took=took, meanwhile=states()["b2"])
wait(lambda: not d.device_db_snapshot.is_fetching()); pump(.3)
say(at_last=states(), asked=[fetches(s) for s in SERVERS])
''', TWO)
    assert out["took"] < 1.5
    assert "stablished" not in out["meanwhile"]         # of before the write: not known now
    assert "stablished" in out["at_last"]["b2"]
    assert out["asked"][1] == 1


def test_the_live_events_of_each_server_are_followed():
    out = run_devices(HELP + '''
d.reload_devices_from_server(quiet=True)
wait(lambda: all(len(e.readers) for e in EVENTS)); pump(.6)
d.reload_devices_from_server(quiet=True); wait(lambda: not d._reload_running); pump(.3)
say(followers=[len(e.readers) for e in EVENTS])
has(SERVERS[1], up("b2"), up("b3")); EVENTS[1].emit()
say(new=wait(lambda: "b3" in [r[0] for r in rows(d.devices_table)]))
# F5 while the second one is offline: when it is back, it is followed as before
w.server_interfaces[1]["online"] = False
d.reload_devices_from_server(quiet=True); wait(lambda: not d._reload_running); pump(.5)
w.server_interfaces[1]["online"] = True
has(SERVERS[1], up("b2"), up("b3"), up("b4")); EVENTS[1].emit()
say(back=wait(lambda: "b4" in [r[0] for r in rows(d.devices_table)]), again=[len(e.readers) for e in EVENTS])
followers = list(d._sse_workers.values())
del w.server_interfaces[1]
d.reload_devices_from_server(quiet=True); wait(lambda: not d._reload_running)
say(gone=wait(lambda: not EVENTS[1].readers), still=len(EVENTS[0].readers))
start = time.monotonic(); w.close()
say(close=time.monotonic() - start, running=[one.isRunning() for one in followers])
''', TWO + LIVE)
    assert out["followers"] == [1, 1] and out["new"]
    assert out["back"] and out["again"] == [1, 1]
    assert out["gone"] and out["still"] == 1
    assert out["close"] < 3 and out["running"] == [False, False]


A, B = "http://192.0.2.1:5050", "http://192.0.2.2:5050"


class _Tab(QObject):
    def __init__(self):
        super().__init__()
        self.main_window = MagicMock()
        self.main_window.all_devices = {
            "TG 0 - p": [{"device_id": "a", "of": A, "protocols": ["BGP"]}],
            "TG 1 - p": [{"device_id": "b", "of": B, "protocols": ["BGP"]}]}

    def get_server_url(self, silent=False):
        return A

    def _server_of(self, device):
        return device["of"]


def _land(snap, server, *ids):
    snap._on_done({"server": server, "ok": True, "error": "", "rows": {i: {"device_id": i, "of": server} for i in ids}})


def test_two_slow_servers_are_not_asked_without_end():
    """The rows of the first are old again when the second one answers."""
    app = QCoreApplication.instance() or QCoreApplication([])
    tab = _Tab(); snap = DeviceDbSnapshot(tab)
    renders = []

    def render():
        renders.append((snap.lookup("a")[0], snap.lookup("b")[0]))
        snap.ensure_fresh("bgp", render)

    with patch.object(_SnapshotWorker, "start") as start:
        render()
        _land(snap, A, "a", "b")            # b was on A before: that row is not of now
        snap._of[A].fetched_at -= 60
        _land(snap, B, "b")
        assert start.call_count == 2
    assert renders == [(PENDING, PENDING), (FOUND, FOUND)]
    assert snap.lookup("b")[1]["of"] == B
    assert sorted((r["device_id"], r["of"]) for r in snap.rows()) == [("a", A), ("b", B)]
    assert app is not None
