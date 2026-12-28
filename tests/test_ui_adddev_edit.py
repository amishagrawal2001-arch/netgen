"""Edit Device in the real window: only what the user changes is changed,
also for a device without a gateway, a DHCP server and a DHCP client."""
import textwrap

import pytest

pytest.importorskip("PyQt5")
from tests.devices_window import run_devices  # noqa: E402

HELPERS = '''
def update(id, step):
    """Edit Device with a click on Update. -> what the messages were about"""
    def shown(box):
        step(box)
        box.ok_button.click()
        return box.result()
    _tab.AddDeviceDialog.exec_ = shown
    before = len(BOXES)
    select(id); d.prompt_edit_device()
    return [title for _, title, _ in BOXES[before:]]
rename = lambda box: box.device_name_input.setText("new")
def mode(*names):
    """Choose these modes of DHCP, one after the other"""
    return lambda box: [box.dhcp_mode_combo.setCurrentText(name) for name in names]
'''
DEVICES = '''
NO_IPV6 = dict(ipv6_address="", ipv6_gateway="")
CLIENT = dict(dhcp_config={"mode": "client"}, dhcp_mode="client", ipv4_address="", ipv4_gateway="",
              loopback_ipv4="192.0.2.9", **NO_IPV6)
'''


def run(code, servers):
    return run_devices(HELPERS + textwrap.dedent(code), DEVICES, servers)


def test_a_protocol_that_is_ticked_runs_only_where_the_device_has_an_address():
    """IPv6 was shown as off, but stored and sent as on."""
    out = run('''
    def tick(box):
        box.bgp_enable_checkbox.click(); box.bgp_use_loopback_checkbox.click(); box.ospf_enable_checkbox.click()
        ticks.extend([box.bgp_toggle_ipv6.isChecked(), box.ospf_toggle_ipv6.isChecked()])
    ticks = []
    said = update("a1", tick)
    say(said=said, ticks=ticks, bgp=device("a1")["bgp_config"], ospf=device("a1")["ospf_config"])
    BOXES.clear(); select("a1"); d.apply_selected_device_silent(); told()
    say(sent=[body["bgp_config"] for _, body in posts(SERVERS[0], "/api/device/bgp/configure")])
    ''', 'has(SERVERS[0], row("a1", loopback_ipv4="192.0.2.1", **NO_IPV6))')
    assert out["said"] == ["Device Updated"] and out["ticks"] == [False, False]
    for config in (out["bgp"], out["ospf"], *out["sent"]):
        assert config["ipv4_enabled"] is True and config["ipv6_enabled"] is False
        assert not config.get("bgp_neighbor_ipv6")
    assert out["sent"]


def test_an_address_without_a_gateway_stays_without_one():
    """An IPv6 address outside of 2001:db8::/64 could not be saved at all, one
    inside got the gateway of the example."""
    out = run('''
    say(said=[update(one, rename) for one in ("a1", "a2")],
        gateways=[device(one)["IPv6 Gateway"] for one in ("a1", "a2")])
    ''', '''
    has(SERVERS[0], row("a1", ipv6_gateway=""), row("a2", vlan="2", ipv6_address="2001:db8::55", ipv6_gateway=""))
    ''')
    assert out["said"] == [["Device Updated"]] * 2, "it had none before, too"
    assert out["gateways"] == ["", ""]


def test_a_gateway_that_goes_is_asked_about():
    out = run('''
    say(said=update("a1", lambda box: box.ipv4_gateway_input.setText("")), text=BOXES[0][2] if BOXES else "")
    ''', 'has(SERVERS[0], row("a1", **NO_IPV6))')
    assert out["said"] == ["Confirm empty gateway on Edit", "Device Updated"]


def test_a_dhcp_server_gets_no_route_and_no_address():
    out = run('''
    say(said=[update(one, rename) for one in ("a1", "a2", "a3")],
        routes=[device(one)["dhcp_config"].get("gateway_route") for one in ("a1", "a3")],
        address=device("a2")["dhcp_config"]["ipv6_server_ip"])
    # A family that the server has not had yet starts with the usual values.
    update("a1", lambda box: box.dhcp_ipv6_enabled_checkbox.setChecked(True))
    say(ipv6=device("a1")["dhcp_config"]["ipv6_server_ip"])
    ''', '''
    V4 = dict(mode="server", pool_start="10.0.1.100", pool_end="10.0.1.120", ipv4_enabled=True, ipv6_enabled=False)
    V6 = dict(mode="server", ipv4_enabled=False, ipv6_enabled=True, ipv6_prefix="64",
              ipv6_pool_start="2001:db8:3::100", ipv6_pool_end="2001:db8:3::1ff")
    SERVER = dict(dhcp_mode="server", protocols=["DHCP"])
    has(SERVERS[0], row("a1", vlan="1", dhcp_config=V4, **SERVER, **NO_IPV6),
        row("a2", vlan="2", dhcp_config=V6, **SERVER),
        row("a3", vlan="3", dhcp_config=dict(V4, gateway_route=["10.0.1.0/24", "10.0.4.0/24"]), **SERVER, **NO_IPV6))
    ''')
    assert out["said"] == [["Device Updated"]] * 3
    # With two routes nothing could be saved: "not a valid CIDR"
    assert out["routes"] == [[], ["10.0.1.0/24", "10.0.4.0/24"]]
    assert out["address"] == "" and out["ipv6"] == "2001:db8::1"


def test_client_and_back_adds_no_gateway():
    out = run('''
    say(said=update("a1", mode("Client", "Server")), gateway=device("a1")["IPv4 Gateway"], ipv4=device("a1")["IPv4"])
    ''', '''
    has(SERVERS[0], row("a1", ipv4_gateway="", dhcp_mode="server", protocols=["DHCP"], **NO_IPV6, dhcp_config=dict(
        mode="server", pool_start="10.0.1.100", pool_end="10.0.1.120", ipv4_enabled=True, ipv6_enabled=False)))
    ''')
    assert out["said"] == ["Device Updated"]
    assert out["gateway"] == "" and out["ipv4"] == "10.0.1.1"


def test_a_client_that_was_a_server_for_a_moment_keeps_its_bgp():
    """BGP was gone, and its tick grey."""
    out = run('''
    seen = {}
    def look(box, name):
        seen[name] = [box.bgp_enable_checkbox.isChecked(), box.bgp_enable_checkbox.isEnabled(),
                      box.loopback_ipv4_input.text()]
    def there_and_back(box):
        mode("Server", "Client")(box); look(box, "mode")
    def off_and_on(box):
        box.dhcp_enable_checkbox.click(); box.dhcp_enable_checkbox.click(); look(box, "tick")
    def without(box):
        box.bgp_enable_checkbox.click(); mode("Server", "Client")(box); look(box, "without")
    say(changes=[changed("a1", there_and_back), changed("a1", off_and_on)], loopback=device("a1")["Loopback IPv4"],
        labels=sorted(device("a1")["protocols"]))
    # What the user takes away does not come back with the mode.
    say(without=changed("a1", without), seen=seen)
    ''', '''
    has(SERVERS[0], row("a1", bgp_config=dict(BGP, ipv6_enabled=False, bgp_neighbor_ipv6="", bgp_update_source_ipv6=""),
                        ospf_config=OSPF, protocols=["DHCP", "BGP", "OSPF"], **CLIENT))
    ''')
    assert out["seen"] == {"mode": [True, True, "192.0.2.9"], "tick": [True, True, "192.0.2.9"],
                           "without": [False, True, "192.0.2.9"]}
    assert out["changes"] == [{}, {}]
    assert out["loopback"] == "192.0.2.9" and out["labels"] == ["BGP", "DHCP", "OSPF"]
    assert out["without"] == {"bgp_config": None}


def test_the_tunnel_of_a_dhcp_client_keeps_its_start():
    """The server refuses a tunnel without a local endpoint."""
    out = run('''
    ends = lambda: [device(one)["vxlan_config"]["tunnels"][0].get("local_ip") for one in ("a1", "a2")]
    update("a1", rename); update("a2", rename)
    say(renamed=ends())
    update("a1", mode("Server", "Client")); update("a2", mode("Server", "Client"))
    say(back=ends())
    def with_an_address(box):
        mode("Server")(box); box.ipv4_checkbox.click(); mode("Client")(box)
    update("a1", with_an_address); update("a2", with_an_address)
    say(address=ends())
    ''', '''
    def tunnel(start):
        return {"tunnels": [dict(vni=5001, vlan_id=101, udp_port=4790, enabled=True, local_ip=start,
                                 remote_peers=["10.0.8.1"])]}
    has(SERVERS[0], row("a1", vlan="1", protocols=["DHCP", "VXLAN"], vxlan_config=tunnel("192.0.2.9"), **CLIENT),
        row("a2", vlan="2", protocols=["DHCP", "VXLAN"], vxlan_config=tunnel("192.0.2.77"),
            **dict(CLIENT, loopback_ipv4="192.0.2.8")))
    ''')
    assert out["renamed"] == out["back"] == out["address"] == ["192.0.2.9", "192.0.2.77"]
