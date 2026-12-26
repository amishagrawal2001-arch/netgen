"""Windows that are closed while a server has not answered yet. A thread that
belongs to a window dies with it, and Qt ends the whole client for that."""
import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402

BEFORE = """
def late(answer):
    def f(_request):
        time.sleep(1)
        return answer
    return f
A = SERVERS[0].answers
"""
START = """
import gc
from PyQt5 import sip

def asked(path):
    return [a for a in SERVERS[0].asked if a[1] == path]

def close_early(path, start):
    '''Run start(window) in the modal window that opens now, and close it as
    soon as the server is asked for path.'''
    def begin():
        window = app.activeModalWidget()
        if window is None:
            QTimer.singleShot(20, begin)
            return
        start(window); wait(lambda: asked(path))
        since = time.monotonic(); window.reject()
        say(closing=time.monotonic() - since)
    QTimer.singleShot(0, begin)

SERVERS[0].asked.clear()
w.server_tree.setCurrentItem(w.server_tree.topLevelItem(0))
"""
END = """
gc.collect(); pump(1.5); gc.collect()
say(alive=True, boxes=BOXES)
"""


def client(code, before):
    return run_client(START + code + END, before=BEFORE + before)


def test_quick_start_wizard():
    out = client("""
close_early("/api/dpdk/status", lambda wizard: wizard.next())
w.show_dpdk_quick_start_wizard()
""", """
A["/api/dpdk/status"] = late({"dpdk_installed": True})
""")
    assert out["alive"] and out["boxes"] == []


def test_setup_rdma():
    out = client("""
def install(window):
    wait(lambda: window.install_btn.isEnabled()); window.install_btn.click()
close_early("/api/admin/install_rdma", install)
w.show_setup_rdma_dialog()
""", """
A["/api/admin/install_rdma"] = late({"started": True, "pid": 1})
""")
    assert out["alive"] and out["boxes"] == []
    assert out["closing"] < .5      # there is nothing to wait for


@pytest.mark.parametrize("path, open_it", [
    ("/api/admin/install_checks/rdma", "w.show_setup_rdma_dialog()"),
    ("/api/admin/install_checks/dpdk", "w.show_dpdk_make_ready_dialog()"),
])
def test_closed_while_the_server_is_checked(path, open_it):
    out = client(f"""
close_early({path!r}, lambda window: None)
{open_it}
""", f"""
A[{path!r}] = late({{"checks": [], "can_start": True}})
A["/api/dpdk/status"] = {{"dpdk_installed": False}}
A["/api/dpdk/interfaces"] = {{"interfaces": []}}
""")
    assert out["alive"] and out["boxes"] == [] and out["closing"] < .5


def test_setup_rdma_tells_a_refusal_also_when_it_is_closed():
    out = client("""
def install(window):
    wait(lambda: window.install_btn.isEnabled()); window.install_btn.click()
close_early("/api/admin/install_rdma", install)
w.show_setup_rdma_dialog()
""", """
A["/api/admin/install_rdma"] = late((403, {"error": "this needs the role admin"}))
""")
    (_kind, title, text), = out["boxes"]
    assert title == "Setup RDMA" and "this needs the role admin" in text


@pytest.mark.parametrize("module, name, servers, asking", [
    ("evpn_active_chip", "EvpnActiveChip", "SERVERS[0].url", "_fetch_in_flight"),
    ("dpdk_readiness_chip", "DpdkReadinessChip", "SERVERS[0].url", "_fetch_in_flight"),
    ("orphan_chip", "OrphanChip", "[SERVERS[0].url]", "_in_flight"),
])
def test_a_chip_in_the_status_bar(module, name, servers, asking):
    out = client(f"""
from widgets.{module} import {name}
holder = QWidget()
chip = {name}(lambda: {servers}, parent=holder, poll_interval_ms=0)
say(asks=wait(lambda: chip.{asking}))
sip.delete(holder); del chip, holder
""", """
for path in ("/api/evpn/type2/list", "/api/dpdk/status", "/api/streams/orphans"):
    A[path] = late({})
""")
    assert out["asks"] and out["alive"]


def test_blast_a_flow():
    out = client("""
from widgets.dpdk_blast_flow_dialog import DpdkBlastFlowDialog
window = DpdkBlastFlowDialog(SERVERS[0].url, parent=w)
window.show(); pump(.3)
window._on_dpdk_ready("ens1f0np0")
wait(lambda: asked("/api/traffic/start"))
window.reject(); sip.delete(window)
wait(lambda: asked("/api/traffic/stop"), 4)
say(stopped=len(asked("/api/traffic/stop")))
""", """
A.update({"/api/dpdk/status": {"dpdk_installed": True},
          "/api/traffic/start": late({"started": 1}),
          "/api/traffic/stop": {"stopped": []}})
""")
    assert out["alive"] and out["boxes"] == []
    assert out["stopped"]


@pytest.mark.parametrize("start, runs", [
    # Tools > Clear All Devices
    ("w.clear_all_devices_on_server()", 'asked("/api/devices/clear_all")'),
    # the look at a server that was just added
    ("w._check_dpdk_and_suggest_setup(SERVERS[0].url)", 'asked("/api/dpdk/status")'),
    # File > Save Session to a slow disk
    ("w.save_session(manual=True)", "getattr(w, '_save_worker', None)"),
])
def test_the_main_window(start, runs):
    out = client(f"""
QInputDialog.getText = staticmethod(lambda *a, **k: ("CLEAR", True))
w._save_session_impl = lambda _tables: (time.sleep(1), (True, "saved"))[1]
{start}
say(runs=wait(lambda: {runs}))
sip.delete(w)
""", """
A["/api/devices/clear_all"] = late({"total": 0, "removed": 0})
A["/api/dpdk/status"] = late({"dpdk_installed": True})
""")
    assert out["runs"] and out["alive"]
