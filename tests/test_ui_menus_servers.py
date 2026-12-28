"""Which server a menu entry is for: the one highlighted on the left, else the
one with a ticked Select box, else the only one. With several, the entry says
so instead of taking one of them."""
import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402
from tests.ui_streams import UNTICKED, run  # noqa: E402

HELP = """
def tick(n, on=True):
    w.server_tree.itemWidget(w.server_tree.topLevelItem(n), 2).setChecked(on); pump(.3)
def click(*servers):
    w.server_tree.clearSelection()
    for n in servers:
        w.server_tree.topLevelItem(n).setSelected(True)
    pump(.3)
def chosen():
    del BOXES[:]
    server = w._one_selected_server("The Entry")
    return [server and server["tg_id"], BOXES[0][2] if BOXES else ""]
"""


def test_the_server_that_an_entry_is_for():
    out = run(HELP + """
click(); say(none=chosen())
tick(1); say(ticked=chosen())
click(0); say(highlighted=chosen())
click(); w.server_tree.topLevelItem(0).child(1).setSelected(True); say(port=chosen())
click(0, 1); say(two=chosen())
click(); tick(0); say(two_ticked=chosen())
""", UNTICKED, rows=5)
    assert out["none"] == [None, "The Entry needs a server. Click one in the list on the left."]
    assert out["ticked"] == [1, ""]
    assert out["highlighted"] == out["port"] == [0, ""]
    for two in out["two"], out["two_ticked"]:
        assert two[0] is None and "TG 0 and TG 1 are selected" in two[1]


def test_the_only_server_needs_no_click():
    out = run_client(HELP + """
click(); tick(0, False); say(one=chosen())
w.server_interfaces.clear(); say(empty=chosen())
""")
    assert out["one"][1] == "" and out["one"][0] is not None
    assert "There is no server yet" in out["empty"][1]


def test_an_entry_for_one_server_does_not_take_the_first_of_several():
    """Clear All Devices cleared the first server of the list."""
    out = run(HELP + """
def said(call):
    del BOXES[:]; call(); pump(.2)
    return BOXES[0][1:] if BOXES else None
click()
say(texts={name: said(getattr(w, name)) for name in (
    "clear_all_devices_on_server", "export_devices_to_file",
    "import_devices_from_file", "show_dpdk_diagnostics", "bind_interface_to_dpdk",
    "unbind_interface_from_dpdk", "configure_hugepages", "load_vfio_modules",
    "configure_iommu", "show_setup_rdma_dialog")},
    changed=[a for s in SERVERS for a in s.asked
             if a[0] != "GET" and "/monitor/" not in a[1]])
""")
    for name, box in out["texts"].items():
        assert box and "TG 0 and TG 1 are selected" in box[1], name
    assert out["changed"] == []


def test_remove_takes_the_ticked_server():
    """It asked for a click on a server whose Select box was ticked."""
    out = run(HELP + """
click(); tick(0, False); del BOXES[:]
w.remove_selected_server(); pump(.5)
say(box=BOXES[0], left=[s["tg_id"] for s in w.server_interfaces], url=SERVERS[1].url)
tick(0, False); del BOXES[:]; w.remove_selected_server(); say(none=BOXES)
""")
    assert out["box"][0] == "question" and out["url"] in out["box"][2]
    assert out["left"] == [0]
    assert [b[1] for b in out["none"]] == ["No Selection"]


def test_clear_all_devices_takes_those_with_changes_too():
    """One with changes to apply stayed in the table, as "Running"."""
    out = run_client(HELP + """
def row(name, **more): return {"Device Name": name, "device_id": name, "Status": "Running", **more}
w.all_devices.update({"TG 0 - ens1f0np0": [row("one"), row("two", _needs_apply=True), row("three", _needs_apply=True),
                                           row("new", _is_new=True, _needs_apply=True)]})
answers = SERVERS[0].answers
answers["/api/devices/clear_all"] = {"total": 3, "removed": 2, "failed": 1, "results": [
    {"device_id": "one", "status_code": 200}, {"device_id": "two", "status_code": 200},
    {"device_id": "three", "status_code": 500}]}
answers["/api/device/database/devices"] = {"count": 1, "devices": [{"device_id": "three", "device_name": "three"}]}
QInputDialog.getText = staticmethod(lambda *_a, **_k: ("CLEAR", True))
tick(0); w.clear_all_devices_on_server(); wait(lambda: BOXES); pump(.5)
say(left=sorted(d["Device Name"] for rows in w.all_devices.values() for d in rows), box=BOXES[-1][1])
""")
    assert out["left"] == ["new", "three"] and out["box"] == "Partial cleanup"


def test_a_device_that_the_server_does_not_have_is_not_running():
    """Of a saved session, with changes to apply. It is kept, and said "Running"."""
    out = run_client(HELP + """
def row(name, **more): return {"Device Name": name, "device_id": name, "Status": "Running", "_needs_apply": True, **more}
w.all_devices.update({"TG 0 - ens1f0np0": [row("gone"), row("there"), row("applied now", _applied_at=1e12)]})
SERVERS[0].answers["/api/device/database/devices"] = {"count": 1, "devices": [
    {"device_id": "there", "device_name": "there", "interface": "ens1f0np0", "status": "Running"}]}
def states(): return {d["Device Name"]: d["Status"] for rows in w.all_devices.values() for d in rows}
w.devices_tab.reload_devices_from_server(); wait(lambda: states()["gone"] != "Running"); say(states=states())
""")
    assert out["states"] == {"gone": "Stopped", "there": "Running", "applied now": "Running"}
