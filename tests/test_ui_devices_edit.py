"""Edit Device shows what is stored, and changes only what the user changes."""
import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402
from tests.devices_window import run_devices  # noqa: E402

# Seven devices with everything on, numbered 1 to 7
HAVE = '''
def bgp(n, **more):
    text = json.dumps(BGP).replace("10.0.1.", f"10.0.{n}.").replace("db8:1:", f"db8:{n}:")
    return dict(json.loads(text), **more)
TUNNELS = [dict(vni=5000 + i, vlan_id=100 + i, udp_port=4790, enabled=True,
                local_ip="10.0.1.1", remote_peers=[f"10.0.8.{i}", "10.0.9.9"],
                bridge_svi_ip=f"10.7{i}.0.1/24") for i in (1, 2)]
DHCP = dict(mode="server", pool_start="10.0.1.100", pool_end="10.0.1.120",
            lease_time="600", gateway_route=["10.0.1.0/24"], ipv4_enabled=True,
            ipv6_enabled=False, additional_pools=["p9"])
def full(n, **more):
    return row(f"a{n}", **dict(dict(
        bgp_config=bgp(n), ospf_config=OSPF, isis_config=ISIS,
        protocols=["BGP", "OSPF", "IS-IS"]), **more))
has(SERVERS[1])
'''


def test_only_the_name_is_changed():
    out = run_devices('''
    shown = {}
    def rename(box):
        shown.update(entry=box.protocol_dropdown.currentText(), remote=box.bgp_remote_as_input.text(),
                     router=box.ospf_router_id_input.text(), hello=box.ospf_hello_interval_input.text(),
                     dead=box.ospf_dead_interval_input.text(), area=box.ospf_area_id_input.text(),
                     restart=box.ospf_graceful_restart_checkbox.isChecked())
        box.device_name_input.setText("new")
    say(changed=changed("a1", rename), shown=shown, name=device("a1")["Device Name"],
        loopbacks=[device("a1")["Loopback IPv4"], device("a1")["Loopback IPv6"]],
        tunnels=[{k: t.get(k) for k in ("vni", "vlan_id", "udp_port", "local_ip", "remote_peers")}
                 for t in device("a1")["vxlan_config"]["tunnels"]],
        labels=device("a1")["protocols"])
    ''', HAVE, '''
    has(SERVERS[0], full(1, vxlan_config={"tunnels": TUNNELS}, dhcp_config=DHCP, dhcp_mode="server",
                         protocols=["BGP", "OSPF", "IS-IS", "DHCP", "VXLAN"]))
    ''')
    assert out["name"] == "new" and out["changed"] == {}
    assert out["shown"] == {
        "entry": "eBGP", "remote": "65020", "router": "192.0.2.4",
        "hello": "3", "dead": "12", "area": "0.0.0.1", "restart": True}
    assert out["loopbacks"] == ["", ""]
    assert out["tunnels"] == [
        {"vni": 5000 + i, "vlan_id": 100 + i, "udp_port": 4790,
         "local_ip": "10.0.1.1", "remote_peers": [f"10.0.8.{i}", "10.0.9.9"]} for i in (1, 2)]
    assert sorted(out["labels"]) == ["BGP", "DHCP", "IS-IS", "OSPF", "VXLAN"]


def test_one_change_at_a_time():
    out = run_devices('''
    say(address=changed("a1", lambda box: box.ipv4_input.setText("10.0.1.7")),
        local_as=changed("a2", lambda box: box.bgp_local_as_input.setText("65011")),
        internal_as=changed("a3", lambda box: box.bgp_local_as_input.setText("65011")),
        no_ipv6=changed("a4", lambda box: box.bgp_toggle_ipv6.setChecked(False)),
        no_gateway=changed("a4", lambda box: box.ipv4_gateway_input.clear()),
        no_bgp=changed("a5", lambda box: box.bgp_enable_checkbox.setChecked(False)),
        labels=device("a5")["protocols"],
        no_ospf=changed("a6", lambda box: box.ospf_enable_checkbox.setChecked(False)),
        gateway=changed("a7", lambda box: box.ipv4_gateway_input.setText("10.0.7.253")),
        area=changed("a7", lambda box: box.ospf_area_id_input.setText("5")),
        restart=changed("a7", lambda box: box.ospf_graceful_restart_checkbox.setChecked(False)))
    ''', HAVE, '''
    has(SERVERS[0], *[full(n) for n in (1, 2, 4, 5, 6, 7)],
        full(3, bgp_config=bgp(3, bgp_remote_asn="65010", mode="iBGP")))
    ''')
    # The sessions start at the address of the device
    assert out["address"] == {"bgp_update_source_ipv4": "10.0.1.7"}
    assert out["local_as"] == {"bgp_asn": "65011"}
    assert out["internal_as"] == {"bgp_asn": "65011", "bgp_remote_asn": "65011"}
    assert out["no_ipv6"] == {"ipv6_enabled": False, "bgp_neighbor_ipv6": "",
                              "bgp_update_source_ipv6": ""}
    assert out["no_bgp"] == {"bgp_config": None} and out["labels"] == ["OSPF", "IS-IS"]
    assert out["no_ospf"] == {"ospf_config": None}
    # Without a gateway there is no neighbor at it, the other one stays
    assert out["no_gateway"] == {"bgp_neighbor_ipv4": "10.0.4.9", "peer_ip": "10.0.4.9"}
    # The neighbor at the gateway moves with it, and so do its route pools
    assert out["gateway"] == {
        "bgp_neighbor_ipv4": "10.0.7.253,10.0.7.9",
        "route_pools": {"10.0.7.254": [], "10.0.7.253": ["pool1"]}}
    assert out["area"] == {"area_id": "0.0.0.5", "area_id_ipv4": "0.0.0.5",
                           "area_id_ipv6": "0.0.0.5"}
    assert out["restart"] == {"graceful_restart_ipv4": False}


def test_a_device_without_an_address_of_its_own():
    """A DHCP client, and one with IPv6 only: no family is turned on, no
    neighbor made up, and the loopback that the dialog cannot show is kept."""
    out = run_devices('''
    rename = lambda box: box.device_name_input.setText("new")
    say(client=changed("a1", rename), v6=changed("a2", rename),
        loopbacks=[device("a1")["Loopback IPv4"], device("a2")["Loopback IPv4"]],
        v4=[device("a2")["bgp_config"].get("ipv4_enabled"), device("a2")["bgp_config"].get("bgp_neighbor_ipv4"),
            device("a2")["ospf_config"]["ipv4_enabled"]])
    ''', HAVE, '''
    has(SERVERS[0],
        full(1, ipv4_address="", ipv4_gateway="", ipv6_address="", ipv6_gateway="", loopback_ipv4="192.0.2.8",
             bgp_config=bgp(1, bgp_neighbor_ipv6="", bgp_update_source_ipv6="", ipv6_enabled=False),
             dhcp_config={"mode": "client"}, dhcp_mode="client", protocols=["BGP", "OSPF", "IS-IS", "DHCP"]),
        full(2, ipv4_address="", ipv4_gateway="", loopback_ipv4="192.0.2.9", ospf_config={"area_id": "0.0.0.3"},
             bgp_config={"bgp_asn": "65010", "bgp_remote_asn": "65020", "bgp_neighbor_ipv6": "2001:db8:2::fe"}))
    ''')
    assert out["client"] == {} and out["v6"] == {}
    assert out["loopbacks"] == ["192.0.2.8", "192.0.2.9"]
    assert out["v4"] == [False, "", False]


def test_use_loopback_is_shown_and_kept():
    out = run_devices('''
    shown = []
    def rename(box):
        shown.extend([box.bgp_use_loopback_checkbox.isChecked(), box.bgp_remote_loopback_ip_input.text()])
        box.device_name_input.setText("new")
    say(name=changed("a1", rename), shown=shown,
        off=changed("a1", lambda box: box.bgp_use_loopback_checkbox.setChecked(False)),
        on=changed("a2", lambda box: (box.bgp_use_loopback_checkbox.setChecked(True),
                                      box.bgp_remote_loopback_ip_input.setText("192.0.2.77"))))
    ''', HAVE, '''
    has(SERVERS[0], full(2), full(1, bgp_config=bgp(1, use_loopback_ip=True,
        bgp_remote_loopback_ip="192.0.2.66", bgp_neighbor_ipv4="192.0.2.66", route_pools={},
        bgp_neighbor_ipv6="2001:db8:66::1", bgp_remote_loopback_ipv6="2001:db8:66::1")))
    ''')
    assert out["shown"] == [True, "192.0.2.66"] and out["name"] == {}
    assert out["off"] == {"use_loopback_ip": False, "peer_ip": "10.0.1.254", "bgp_neighbor_ipv4": "10.0.1.254",
                          "bgp_neighbor_ipv6": "2001:db8:1::fe"}
    assert out["on"]["bgp_neighbor_ipv4"] == "192.0.2.77,10.0.2.9"


def test_add_device_keeps_the_remote_as_when_another_protocol_is_ticked():
    out = run_client('''
    from widgets.add_device_dialog import AddDeviceDialog
    box = AddDeviceDialog(None, default_iface="TG 0 - ens1f0np0")
    box.bgp_enable_checkbox.setChecked(True)
    box.protocol_dropdown.setCurrentText("eBGP")
    box.bgp_local_as_input.setText("65010"); box.bgp_remote_as_input.setText("65020")
    box.ospf_enable_checkbox.setChecked(True); box.isis_enable_checkbox.setChecked(True)
    kept = [box.bgp_remote_as_input.text(), box.protocol_dropdown.currentText()]
    box.protocol_dropdown.setCurrentText("iBGP")
    say(kept=kept, internal=box.bgp_remote_as_input.text(), loopback=box.loopback_ipv4_input.text())
    ''')
    assert out["kept"] == ["65020", "eBGP"]
    assert out["internal"] == "65010"
    assert out["loopback"]              # a new device still gets one


def _update(id, change):
    """Edit Device with a click on the real Update button."""
    return f'''
def shown(box):
    {change}
    box.ok_button.click()
    say(saved=box.result() == box.Accepted)
    return box.result()
_tab.AddDeviceDialog.exec_ = shown
select("{id}"); d.prompt_edit_device()
say(said=[title for _, title, _ in BOXES], name=device("{id}")["Device Name"])
'''


def test_the_same_port_on_another_server_does_not_stop_an_edit():
    lo = 'loopback_ipv4="192.0.2.1"'
    out = run_devices(_update("a1", 'box.device_name_input.setText("new")'), f'''
has(SERVERS[0], row("a1", {lo})); has(SERVERS[1], row("b2", {lo}))
''')
    assert out["said"] == ["Device Updated"] and out["saved"] and out["name"] == "new"


def test_a_port_or_loopback_in_use_still_stops_it():
    before = '''
has(SERVERS[0], row("a1"), row("a3", vlan="20")); has(SERVERS[1], row("b2", loopback_ipv4="192.0.2.1"))
'''
    out = run_devices(_update("a1", 'box.vlan_input.setText("20")'), before)
    assert out["said"] == ["Duplicate Interface + VLAN"] and not out["saved"]
    out = run_devices(_update("a1", 'box.loopback_ipv4_input.setText("192.0.2.1")'), before)
    assert out["said"] == ["Duplicate Address"] and not out["saved"]
