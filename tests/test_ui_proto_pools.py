"""The windows for route pools and DHCP pools do not wait for the server: they
open at once, say what is going on, and tell what went wrong."""
import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402
from tests.devices_window import run_devices  # noqa: E402

SLOW = '''
A = SERVERS[0].answers
def slow(answer, seconds=.6):
    """An answer that takes a while."""
    def said(request):
        time.sleep(seconds)
        return answer(request) if callable(answer) else answer
    return said
def asked(*methods):
    return [f"{how} {path}" for how, path, _ in SERVERS[0].asked if how in methods and "pools" in path]
'''

ROUTES = SLOW + '''
from widgets.add_bgp_route_dialog import ManageRoutePoolsDialog
POOLS = [{"name": n, "subnet": "192.0.2.0/24", "address_family": "ipv4", "count": 1,
          "first_host": "", "last_host": ""} for n in "abc"]
def shown():
    return [r[1] for r in rows(p.pools_table)]
def off():
    return [b.text() for b in p.findChildren(QPushButton) if not b.isEnabled()]
'''


def test_the_route_pools_window_opens_before_the_server_answers():
    out = run_client(ROUTES + '''
A["/api/bgp/pools"] = slow({"pools": POOLS})
IN_WINDOW.clear()
start = time.monotonic()
p = ManageRoutePoolsDialog(w.devices_tab, None, SERVERS[0].url); p.show()
say(opened=time.monotonic() - start, says=p.state_label.text(), off=off())
p.pool_name_input.setText("customers")
wait(p.save_button.isEnabled)
say(rows=shown(), kept=p.pool_name_input.text(), after=p.state_label.text(), waited=IN_WINDOW)
''')
    assert out["opened"] < .5 and out["waited"] == []
    assert "Fetching" in out["says"] and set(out["off"]) == {"Add Pool", "Save", "Delete Selected"}
    assert out["rows"] == ["a", "b", "c"] and out["kept"] == "customers" and out["after"] == ""


def test_it_tells_that_the_route_pools_could_not_be_fetched():
    out = run_client(ROUTES + '''
A["/api/bgp/pools"] = (500, {"error": "the database is locked"})
p = ManageRoutePoolsDialog(w.devices_tab, None, SERVERS[0].url); p.show()
wait(p.save_button.isEnabled)
say(says=p.state_label.text(), off=off())
''')
    assert "the database is locked" in out["says"] and out["off"] == []


def test_route_pools_are_deleted_beside_the_window():
    """One is refused: it stays in the table, and the reason is told."""
    out = run_client(ROUTES + '''
A["/api/bgp/pools/a"] = slow({"ok": True})
A["/api/bgp/pools/b"] = (409, {"error": "b is in use"})
A["/api/bgp/pools/c"] = {"ok": True}
IN_WINDOW.clear()
mine = list(POOLS)
p = ManageRoutePoolsDialog(w.devices_tab, mine, SERVERS[0].url); p.show()
for row in range(3):
    p.pools_table.cellWidget(row, 0).setChecked(True)
p.delete_selected_button.click()
say(off=off(), says=p.state_label.text())
wait(p.save_button.isEnabled)
say(rows=shown(), left=[x["name"] for x in mine], box=BOXES[-1], off_after=off(),
    asked=asked("DELETE"), waited=IN_WINDOW)
''')
    assert out["waited"] == [] and "Deleting 3" in out["says"]
    assert out["off"].count("Remove") == 3 and "Save" in out["off"] and "Cancel" not in out["off"]
    assert out["asked"] == [f"DELETE /api/bgp/pools/{n}" for n in "abc"]
    assert out["rows"] == out["left"] == ["b"] and out["off_after"] == []
    kind, _, text = out["box"]
    assert kind == "warning" and "Deleted 2 of 3" in text and "b is in use" in text


def test_the_route_pools_window_can_be_closed_while_it_deletes():
    out = run_client(ROUTES + '''
import gc
A["/api/bgp/pools/a"] = slow({"ok": True})
A["/api/bgp/pools/b"] = slow((409, {"error": "b is in use"}))
mine = list(POOLS)
def use():
    p = ManageRoutePoolsDialog(w.devices_tab, mine, SERVERS[0].url)
    for row in range(2):
        p.pools_table.cellWidget(row, 0).setChecked(True)
    QTimer.singleShot(50, p.delete_selected_button.click)
    QTimer.singleShot(300, p.reject)
    p.exec_()
    QTimer.singleShot(0, p.deleteLater)
use(); gc.collect()
from utils import devices_tab_background as background
wait(lambda: not background.busy())
say(left=[x["name"] for x in mine], boxes=[b for b in BOXES if b[0] != "question"],
    bar=w.statusBar().currentMessage())
''')
    assert out["left"] == ["b", "c"] and out["boxes"] == []
    assert "Deleted 1 of 2" in out["bar"] and "b is in use" in out["bar"]


def test_a_cell_of_the_route_pools_takes_no_text_that_is_not_saved():
    out = run_client(ROUTES + '''
p = ManageRoutePoolsDialog(w.devices_tab, list(POOLS), SERVERS[0].url); p.show()
say(edits=int(p.pools_table.editTriggers()))
''')
    assert out["edits"] == 0


DHCP = SLOW + '''
from utils import devices_tab_dhcp as dhcp
POOL = {"name": "lab", "pool_start": "192.0.2.10", "pool_end": "192.0.2.20", "relay_return_hop": "10.0.0.9"}
A["/api/dhcp/pools"] = slow({"pools": [POOL]})
def off():
    return [b.text() for b in p.findChildren(QPushButton) if not b.isEnabled()]
def manage():
    global p
    p = dhcp.ManageDHCPPoolsDialog(w.devices_tab, SERVERS[0].url); p.show()
def ready():
    return wait(lambda: p.add_button.isEnabled())
def fill(*answers):
    """The dialog of one pool: each time it opens, the next of `answers` fills it."""
    left = list(answers)
    def opened(box):
        SEEN.append(box.get_payload())
        if not left or left[0] is None:
            return box.Rejected
        left.pop(0)(box)
        return box.Accepted
    dhcp.DHCPPoolDialog.exec_ = opened
SEEN = []
'''


def test_the_dhcp_pools_window_opens_before_the_server_answers():
    out = run_client(DHCP + '''
IN_WINDOW.clear()
start = time.monotonic(); manage()
say(opened=time.monotonic() - start, says=p.state_label.text(), off=off())
ready()
say(rows=[r[0] for r in rows(p.table)], after=p.state_label.text())
A["/api/dhcp/pools"] = (500, {"error": "the database is locked"})
p.refresh_button.click(); ready()
say(failed=p.state_label.text(), still=[r[0] for r in rows(p.table)], waited=IN_WINDOW)
''')
    assert out["opened"] < .5 and out["waited"] == []
    assert "Fetching" in out["says"] and len(out["off"]) == 4 and "Close" not in out["off"]
    assert out["rows"] == out["still"] == ["lab"] and out["after"] == ""
    assert "the database is locked" in out["failed"]


def test_a_refused_dhcp_pool_is_not_typed_again():
    """The dialog comes again with everything that was typed."""
    out = run_client(DHCP + '''
said = [(400, {"error": "the range is too small"}), (201, {})]
A[("POST", "/api/dhcp/pools")] = lambda r: said.pop(0)
A[("PUT", "/api/dhcp/pools/lab")] = slow({})
IN_WINDOW.clear()
manage(); ready()
def first(box):
    box.pool_name_edit.setText("new"); box.pool_start_edit.setText("192.0.2.30"); box.pool_end_edit.setText("192.0.2.30")
    box.lease_time_spin.setValue(900)
fill(first, lambda box: box.pool_end_edit.setText("192.0.2.40"))
p.add_button.click(); ready(); pump(.1); ready()
sent = [b for how, path, b in SERVERS[0].asked if how == "POST" and path == "/api/dhcp/pools"]
say(box=BOXES[-1], again=SEEN[1], sent=[(b["name"], b["pool_end"], b["lease_time"]) for b in sent])
SEEN.clear(); fill(lambda box: box.description_edit.setText("mine"))
p.table.selectRow(0); p.edit_button.click()
say(says=p.state_label.text())
ready()
say(edited=SEEN[0]["relay_return_hop"], put=[b for how, path, b in SERVERS[0].asked if how == "PUT"], waited=IN_WINDOW)
''')
    assert out["box"][0] == "warning" and "the range is too small" in out["box"][2]
    assert (out["again"]["name"], out["again"]["pool_end"], out["again"]["lease_time"]) == ("new", "192.0.2.30", 900)
    assert out["sent"] == [["new", "192.0.2.30", 900], ["new", "192.0.2.40", 900]]
    assert "lab" in out["says"] and out["waited"] == []
    put, = out["put"]
    assert out["edited"] == put["relay_return_hop"] == "10.0.0.9" and put["description"] == "mine"


def test_a_dhcp_pool_is_deleted_beside_the_window():
    out = run_client(DHCP + '''
A[("DELETE", "/api/dhcp/pools/lab")] = slow((409, {"error": "lab is in use by dev1"}))
IN_WINDOW.clear()
manage(); ready(); p.table.selectRow(0)
p.delete_button.click()
say(says=p.state_label.text(), off=off())
ready()
say(box=BOXES[-1], rows=[r[0] for r in rows(p.table)])
p.table.selectRow(0); p.delete_button.click(); p.close(); pump(1)
say(boxes=len([b for b in BOXES if b[0] == "warning"]), bar=w.statusBar().currentMessage(), waited=IN_WINDOW)
''')
    assert "Deleting" in out["says"] and len(out["off"]) == 4 and out["waited"] == []
    assert out["box"][:2] == ["warning", "Delete Failed"] and "in use by dev1" in out["box"][2]
    assert out["rows"] == ["lab"] and out["boxes"] == 1 and "in use by dev1" in out["bar"]


ATTACH = DHCP + '''
SERVERS.append(Server())
h = w.devices_tab.dhcp_handler
def device(**config):
    A["/api/device/database/devices/d1"] = slow({"device_id": "d1", "dhcp_config": config})
def row(server=0):
    """The DHCP table with one server, which `server` told about."""
    h._populate_dhcp_table([{"device_id": "d1", "device_name": "dev1", "mode": "server",
                             "dhcp_config": {"gateway": "192.0.2.1"}}], SERVERS[server].url)
    w.devices_tab.dhcp_table.selectRow(0)
def posted(server=0):
    return [b for how, path, b in SERVERS[server].asked if path == "/api/device/dhcp/server/attach_pools"]
import widgets.devices_tab as _tab
RESULTS = []
_tab.MultiDeviceResultsDialog.exec_ = lambda box: RESULTS.append(
    [box.windowTitle()] + [label.text() for label in box.findChildren(QLabel)])
'''


def test_attach_opens_before_the_server_answers():
    """OK would detach every pool as long as none is in the table."""
    out = run_client(ATTACH + '''
A["/api/device/dhcp/server/attach_pools"] = {}
device(pool_names={"primary": "lab", "additional": []})
row()
def use(box):
    box.show()
    say(says=box.state_label.text(), ok=box.ok_button.isEnabled(), gateway=box.gateway_override_edit.text())
    box.gateway_override_edit.setText("192.0.2.2")
    wait(box.ok_button.isEnabled)
    say(rows=[r[2] for r in rows(box.table)], ticked=box.table.cellWidget(0, 1).isChecked(), after=box.state_label.text())
    box.accept()
    return box.Accepted
dhcp.AttachDHCPPoolsDialog.exec_ = use
IN_WINDOW.clear()
w.devices_tab.dhcp_attach_button.click()
wait(lambda: RESULTS)
say(sent=posted(), waited=IN_WINDOW, result=RESULTS)
''')
    assert "Fetching" in out["says"] and out["ok"] is False and out["gateway"] == "192.0.2.1"
    assert out["rows"] == ["lab"] and out["ticked"] and out["after"] == "" and out["waited"] == []
    body, = out["sent"]
    assert (body["primary_pool"], body["gateway"]) == ("lab", "192.0.2.2")
    assert "dev1" in " ".join(out["result"][0])


def test_attach_can_not_detach_all_when_the_pools_are_unknown():
    out = run_client(ATTACH + '''
A["/api/dhcp/pools"] = (503, {"error": "the server is starting"})
device()
row()
def use(box):
    box.show()
    wait(lambda: "Fetching" not in box.state_label.text())
    say(says=box.state_label.text(), ok=box.ok_button.isEnabled())
    return box.Rejected
dhcp.AttachDHCPPoolsDialog.exec_ = use
w.devices_tab.dhcp_attach_button.click()
''')
    assert "the server is starting" in out["says"] and out["ok"] is False


def test_apply_and_detach_of_dhcp_pools_do_not_wait_in_the_window():
    """And they ask the server that the row is from, not the selected one."""
    out = run_client(ATTACH + '''
import widgets.preflight_bar as bar
kicked = []
bar.kick_refresh = lambda *_a: kicked.append(1)
B = SERVERS[1].answers
B["/api/device/database/devices/d1"] = slow({"dhcp_config": {"pool_names": {"primary": "lab"}}})
B["/api/device/dhcp/server/attach_pools"] = slow({})
row(1)
IN_WINDOW.clear()
apply = w.devices_tab.dhcp_apply_button
apply.click(); h.apply_dhcp_pools()             # the second one adds nothing
say(bar=w.statusBar().currentMessage(), off=not apply.isEnabled())
wait(lambda: RESULTS); pump(.2)
say(applied=posted(1), title=RESULTS[0][0], kicked=len(kicked), on=apply.isEnabled())
RESULTS.clear(); SERVERS[1].asked.clear(); row(1)
B["/api/device/dhcp/server/attach_pools"] = slow((500, {"error": "dnsmasq does not stop"}))
h.delete_selected_dhcp_row()
wait(lambda: RESULTS)
say(detached=posted(1), refused=RESULTS[0], other=posted(0), waited=IN_WINDOW)
''')
    assert "dev1" in out["bar"] and out["off"] and out["on"] and out["waited"] == []
    assert [b["primary_pool"] for b in out["applied"]] == ["lab"] and out["title"] == "DHCP Pools Applied"
    assert out["kicked"] == 1 and out["other"] == []
    assert out["detached"] == [{"device_id": "d1", "detach_all": True}]
    assert out["refused"][0] == "DHCP Detach Failed" and "dnsmasq does not stop" in " ".join(out["refused"])


def test_apply_tells_that_the_device_could_not_be_read():
    out = run_client(ATTACH + '''
A["/api/device/database/devices/d1"] = slow((404, {"error": "Device not found"}))
row()
h.apply_dhcp_pools()
wait(lambda: BOXES)
say(box=BOXES[-1], sent=posted(), on=w.devices_tab.dhcp_apply_button.isEnabled())
''')
    assert out["box"][0] == "warning" and "dev1" in out["box"][2] and "Device not found" in out["box"][2]
    assert out["sent"] == [] and out["on"]


_ATTACH = '''
import widgets.add_bgp_route_dialog as _pools
SHOWN = []


def attach(proto, id="a1"):
    """Attach Route Pools: what the dialog offers, or what a box said."""
    table, handler = getattr(d, proto + "_table"), getattr(d, proto + "_handler")
    del SHOWN[:], BOXES[:]
    if not table.selectedItems():
        select(id, table)
    handler.prompt_attach_route_pools()
    handler.prompt_attach_route_pools()         # a second click while it asks
    wait(lambda: SHOWN or BOXES)
    pump(.2)
    return list(SHOWN) or [box[2].splitlines()[0] for box in BOXES]


def _shown(dialog):
    SHOWN.append(sorted((p["name"], p["subnet"]) for p in dialog.available_pools))
    return dialog.Rejected
_pools.AttachRoutePoolsDialog.exec_ = _shown
d.update_bgp_table(), d.update_ospf_table(), d.update_isis_table()
'''
_ALL = '''
has(SERVERS[0], row("a1", protocols=["BGP", "OSPF", "IS-IS"], bgp_config=dict(BGP, route_pools={}),
                    ospf_config=dict(OSPF, route_pools={}), isis_config=ISIS))
'''


def test_attach_offers_the_pools_of_the_server_to_a_new_client():
    """'No route pools have been defined', while the server had four and
    'Manage Route Pools' showed them."""
    out = run_devices(_ATTACH + '''
say(new=[attach("bgp"), attach("ospf"), attach("isis")])
# What is known here stays as it is here
w.bgp_route_pools = [dict(name="p1", subnet="10.9.0.0/24", count=1, address_family="ipv4")]
say(both=attach("bgp"), kept=[p["name"] for p in w.bgp_route_pools])
''', _ALL + '''
SERVERS[0].answers["/api/bgp/pools"] = {"pools": [
    {"name": "p1", "subnet": "10.1.0.0/24", "count": 5, "address_family": "ipv4"},
    {"name": "p2", "subnet": "10.2.0.0/24", "count": 5, "address_family": "ipv4"}]}
SERVERS[1].answers["/api/bgp/pools"] = {"pools": [
    {"name": "other", "subnet": "10.3.0.0/24", "count": 5, "address_family": "ipv4"}]}
''')
    assert out["new"] == [[[["p1", "10.1.0.0/24"], ["p2", "10.2.0.0/24"]]]] * 3
    assert out["both"] == [[["p1", "10.9.0.0/24"], ["p2", "10.2.0.0/24"]]]
    assert out["kept"] == ["p1", "p2"]


def test_attach_tells_why_it_has_no_pools():
    out = run_devices(_ATTACH + '''
say(none=attach("bgp"))
SERVERS[0].answers["/api/bgp/pools"] = (500, {"error": "database is locked"})
say(broken=attach("ospf"))
w.bgp_route_pools = [dict(name="p1", subnet="10.9.0.0/24", count=1, address_family="ipv4")]
say(own=attach("isis"))
''', _ALL + 'SERVERS[0].answers["/api/bgp/pools"] = {"pools": []}')
    assert out["none"] == ["No route pools have been defined."]
    assert out["broken"] == ["The route pools could not be fetched from the server: database is locked."]
    assert out["own"] == [[["p1", "10.9.0.0/24"]]]


@pytest.mark.parametrize("window, opens, title", [
    ("widgets.add_bgp_route_dialog.ManageRoutePoolsDialog", "prompt_manage_route_pools", "Manage BGP Route Pools"),
    ("utils.devices_tab_dhcp.ManageDHCPPoolsDialog", "dhcp_handler.manage_dhcp_pools", "Manage DHCP Pools")])
def test_a_pools_window_says_of_which_server_they_are(window, opens, title):
    """With two servers selected it is about the first one, and did not say so."""
    module, name = window.rsplit(".", 1)
    out = run_client(f"""
from PyQt5.QtCore import QTimer
from {module} import {name}
def look():
    p = [x for x in app.topLevelWidgets() if isinstance(x, {name})][0]
    say(title=p.windowTitle(), url=p.server_url)
    p.reject()
QTimer.singleShot(300, look)
w.devices_tab.{opens}()
say(first=w.devices_tab.get_server_url(silent=True))
""")
    assert out["url"] == out["first"]
    assert out["title"].startswith(title + " – TG 0 · ")
