"""The threads of the Devices tab: one that is destroyed while it runs, or
ended by force, takes the client with it."""
import pytest

pytest.importorskip("PyQt5")
from tests.devices_window import run_devices  # noqa: E402

DEVICES = '''
has(SERVERS[0], *(row(n, protocols=["BGP", "OSPF", "IS-IS", "DHCP"], isis_config=ISIS, ospf_config=OSPF,
                      dhcp_config={"mode": "server", "pool_names": {"primary": "lab"}},
                      bgp_config=dict(BGP, bgp_neighbor_ipv4="10.0.1.254", bgp_neighbor_ipv6="")) for n in ("a1", "a2")))
'''


def test_no_thread_is_destroyed_by_qt_or_ended_by_force():
    """Its Python object, which utils/qthread_keepalive holds, is its owner."""
    out = run_devices('''
import traceback
from PyQt5.QtCore import QThread
CALLS, RAN = [], set()
def watched(name):
    real = getattr(QThread, name)
    def call(self, *args):
        place = traceback.extract_stack()[-2]
        CALLS.append(f"{name} in {os.path.basename(place.filename)}: {place.name}")
        return real(self, *args)
    setattr(QThread, name, call)
for name in ("deleteLater", "setParent", "terminate"):
    watched(name)
started = QThread.start
def start(self, *a):
    RAN.add(type(self).__name__); return started(self, *a)
QThread.start = start
SERVERS[0].answers["/api/device/ping"] = {"success": True}
SERVERS[0].answers["/api/device/dhcp/server/attach_pools"] = {}

def do(what, n=1):
    BOXES.clear(); what(); told(); pump(.2)
for slug in ("bgp", "ospf", "isis"):
    select("a1", getattr(d, f"{slug}_table")); do(getattr(d, f"apply_{slug}_configurations"))
select("a1"); do(d.apply_selected_device_silent); do(d.apply_selected_device_silent)
select("a1"); do(d.ping_selected_device)
d.dhcp_handler.refresh_dhcp_status(); pump(.5)
d.dhcp_handler._populate_dhcp_table([{"device_id": "a1", "device_name": "a1", "mode": "server"}], SERVERS[0].url)
d.dhcp_table.selectRow(0); do(d.dhcp_handler.apply_dhcp_pools)
d.reload_devices_from_server(); pump(.5)
d.refresh_arp_selected_device(); pump(1)
QMessageBox.exec_ = lambda box: QMessageBox.Save
w.close(); pump(.3)
say(calls=sorted({c for c in CALLS if "devices_tab" in c}), ran=sorted(RAN))
''', DEVICES)
    assert out["calls"] == []
    assert {"ApplyBGPWorker", "ApplyOSPFWorker", "ApplyISISWorker", "MultiDeviceApplyWorker", "PingWorker",
            "RefreshDHCPWorker", "DHCPPoolPostWorker"} <= set(out["ran"])


@pytest.mark.parametrize("deletes", [False, True])
def test_the_client_can_be_closed_while_a_device_is_applied(deletes):
    """run_client() fails when the client crashes, or does not end. With
    `deletes` the Apply waits for a Delete that is still under way: it is not
    sent any more."""
    out = run_devices(f"deletes = {deletes}" + '''
import gc
def slow(r):
    time.sleep(3); return {"status": "ok"}
SERVERS[0].answers[("POST", "/api/bgp/cleanup" if deletes else "/api/device/apply")] = slow
QMessageBox.exec_ = lambda box: QMessageBox.Save        # unsaved work
if deletes:
    select("a1", d.bgp_table); d.delete_bgp_button.click(); pump(.1)
select("a1"); d.apply_selected_device_silent(); pump(.2)
start = time.monotonic(); QTimer.singleShot(0, w.close); app.exec_()
say(took=time.monotonic() - start, sent=[p for p, _ in posts(SERVERS[0]) if "force-check" not in p])
sys.stdout.flush()
del w, d; gc.collect(); sys.exit(0)
''', DEVICES)
    assert out["took"] < 2.5
    assert out["sent"] == ["/api/bgp/cleanup" if deletes else "/api/device/apply"]


@pytest.mark.parametrize("slug", ["bgp", "ospf", "isis"])
def test_an_apply_sends_five_devices_at_a_time(slug):
    """They went one after the other: with route pools, ten seconds for each.
    The results are still listed in the order of the devices."""
    names = [f"n{i}" for i in range(7)]
    out = run_devices(f"slug, NAMES = {slug!r}, {names}" + '''
import threading
GATE, NOW, MOST = threading.Lock(), [], []
def slow(r):
    with GATE:
        NOW.append(1); MOST.append(len(NOW))
    time.sleep(.5 if len(MOST) == 1 else .2)        # the first one answers late
    with GATE:
        NOW.pop()
    return 500, {"error": "no room"}
SERVERS[0].answers[("POST", f"/api/device/{slug}/configure")] = slow
getattr(d, f"apply_{slug}_configurations")(); told()
say(most=max(MOST), sent=len(MOST), said=str(BOXES[-1]))
''', f'''
has(SERVERS[0], *(row(n, protocols=["BGP", "OSPF", "IS-IS"], isis_config=ISIS, ospf_config=OSPF, bgp_config=BGP)
                  for n in {names}))
''')
    assert (out["most"], out["sent"]) == (5, 7)
    places = [out["said"].index(name) for name in names]
    assert places == sorted(places) and out["said"].count("no room") == 7


def test_an_apply_names_the_device_that_it_cannot_handle():
    """The thread of such a device ended, and the results did not have it."""
    from utils.devices_tab_bgp import apply_to_all

    def apply_one(device):
        if device["Device Name"] == "n1":
            raise ValueError("odd config")
        return {"results": [f"ok {device['Device Name']}"], "success_count": 1, "failed_count": 0}

    total = apply_to_all(apply_one, [{"Device Name": f"n{i}"} for i in range(3)])
    assert (total["success_count"], total["failed_count"]) == (2, 1)
    assert total["results"][::2] == ["ok n0", "ok n2"]
    assert total["results"][1].startswith("❌ n1: ") and "odd config" in total["results"][1]
