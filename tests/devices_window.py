"""The client window with made-up devices on two made-up servers, for the
tests of the Devices tab. See client_window.py.

    out = run_devices('''
    edit("a1", lambda box: box.device_name_input.setText("new"))
    say(bgp=device("a1")["bgp_config"])
    ''', '''
    has(SERVERS[0], row("a1", bgp_config=BGP, protocols=["BGP"]))
    ''')
"""
import textwrap

from tests.client_window import run_client

_BEFORE = r'''
SERVERS.append(Server())
ARGS = {}
BGP = dict(bgp_asn="65010", bgp_remote_asn="65020", mode="eBGP",
           bgp_keepalive="10", bgp_hold_time="30",
           ipv4_enabled=True, ipv6_enabled=True,
           bgp_neighbor_ipv4="10.0.1.254,10.0.1.9",
           bgp_neighbor_ipv6="2001:db8:1::fe",
           bgp_update_source_ipv4="10.0.1.1",
           bgp_update_source_ipv6="2001:db8:1::1",
           route_pools={"10.0.1.254": ["pool1"]})
OSPF = dict(area_id="0.0.0.1", area_id_ipv4="0.0.0.1", area_id_ipv6="0.0.0.2",
            router_id="192.0.2.4", hello_interval="3", dead_interval="12",
            ipv4_enabled=True, ipv6_enabled=True, graceful_restart=False,
            graceful_restart_ipv4=True, graceful_restart_ipv6=False,
            p2p_ipv4=True, p2p_ipv6=False, route_pools={"IPv4": ["pool2"]})
ISIS = dict(area_id="49.0001.0000.0000.0001.00", system_id="0000.0000.0001",
            level="Level-1", hello_interval="10", hello_multiplier="4",
            metric="20", ipv4_enabled=True, ipv6_enabled=True)
DEVICES = "/api/device/database/devices"


def row(id, name="", iface="ens1f0np0", **more):
    """A device as the database of a server has it."""
    n = int(id[-1])
    return dict(dict(
        device_id=id, device_name=name or id, interface=iface, vlan="0",
        ipv4_address=f"10.0.{n}.1", ipv4_mask="24", ipv4_gateway=f"10.0.{n}.254",
        ipv6_address=f"2001:db8:{n}::1", ipv6_mask="64",
        ipv6_gateway=f"2001:db8:{n}::fe", mac_address=f"02:00:00:00:00:0{n}",
        loopback_ipv4="", loopback_ipv6="", protocols=[], status="Running"),
        **more)


def has(server, *rows):
    """`server` has these devices, and takes every Apply, Start and Remove."""
    server.answers[DEVICES] = {"count": len(rows), "devices": list(rows)}
    for one in rows:
        server.answers[f"{DEVICES}/{one['device_id']}"] = one
    for path in ("apply", "start", "stop", "cleanup", "bgp/configure",
                 "ospf/configure", "isis/configure", "vxlan/apply"):
        server.answers[("POST", f"/api/device/{path}")] = {"status": "ok", "success": True}
    server.answers[("POST", "/api/device/remove")] = {
        "status": "removed", "database_removed": True}


def session(*servers):
    with open(TMP + "/session.json", "w") as f:
        json.dump({"servers": [
            {"tg_id": n, "address": s.url, "interfaces": [], "online": True}
            for n, s in enumerate(servers)], "streams": {}, "devices": {}}, f)


session(*SERVERS)
'''

_BESIDE = r'''
d = w.devices_tab
import widgets.devices_tab as _tab


def _results(box):
    BOXES.append(("results", box.windowTitle(), "\n".join(
        label.text() for label in box.findChildren(QLabel))))
_tab.MultiDeviceResultsDialog.exec_ = _tab.MultiDeviceResultsDialog.open = _results


def devices():
    return [one for group in w.all_devices.values() for one in group]


def device(id):
    return next((one for one in devices() if one.get("device_id") == id), None)


def line(id, table=None):
    """The first row of this device in a table (the Devices table)."""
    table = table or d.devices_table
    return next((r for r in range(table.rowCount()) if d._device_in_row(r, table) == id), None)


def cell(id, column, table=None):
    return (table or d.devices_table).item(line(id, table), column)


def select(id, table=None):
    table = table or d.devices_table
    table.clearSelection()
    table.selectRow(line(id, table))


def edit(id, change, table=None):
    """Edit Device: `change` gets the dialog, then Update is clicked."""
    def shown(box):
        change(box)
        return box.Accepted
    _tab.AddDeviceDialog.exec_ = shown
    select(id)
    d.prompt_edit_device()


def changed(id, change):
    """What an Edit changes in the stored protocol configs."""
    keys = ("bgp_config", "ospf_config", "isis_config", "dhcp_config")
    before = json.loads(json.dumps({k: device(id).get(k) or {} for k in keys}))
    edit(id, change)
    out = {}
    for key in keys:
        now = device(id).get(key)
        if now is None and before[key]:
            out[key] = None
        for name, value in before[key].items() if now is not None else ():
            if now.get(name) != value and name != "interface":
                out[name] = now.get(name)
    return json.loads(json.dumps(out))


def told():
    """Wait until an Apply says how it went."""
    return wait(lambda: any(kind != "question" for kind, *_ in BOXES))


def posts(server, path=""):
    """What `server` was asked to do: [(path, body)]."""
    return [(p, body) for how, p, body in list(server.asked)
            if how == "POST" and path in p]


wait(lambda: all(s.get("online") for s in w.server_interfaces))
# The first server is the selected one
w.server_tree.setCurrentItem(w.server_tree.topLevelItem(0))
d.reload_devices_from_server()
_loaded = wait(lambda: d.devices_table.rowCount() >= len(ROWS))
pump(.3)
if not _loaded:
    raise SystemExit(f"devices missing: {rows(d.devices_table)}")
BOXES.clear()
for _s in SERVERS:
    _s.asked.clear()
'''


def run_devices(code: str, *before: str, timeout: float = 60) -> dict:
    """run_client() with the names above. `before` says what the servers have."""
    count = "\nROWS = [r for s in SERVERS for r in s.answers[DEVICES]['devices']]\n"
    return run_client(_BESIDE + textwrap.dedent(code),
                      before=_BEFORE + "".join(map(textwrap.dedent, before)) + count,
                      timeout=timeout)
