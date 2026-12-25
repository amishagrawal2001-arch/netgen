"""OSPF and the address families that a device has: with an address that comes
later, and for each device of a batch."""
from tests.devices_window import run_devices


def test_edit_brings_a_protocol_to_a_new_address():
    out = run_devices('''
    def add_ipv6(box):
        box.ipv6_checkbox.setChecked(True)
        box.ipv6_input.setText("2001:db8:9::1"); box.ipv6_gateway_input.setText("2001:db8:9::fe")
        ticks.extend([box.ospf_toggle_ipv6.isChecked(), box.isis_toggle_ipv6.isChecked()])
    ticks = []
    edit("a1", add_ipv6)
    say(ticks=ticks, ospf=device("a1")["ospf_config"]["ipv6_enabled"], isis=device("a1")["isis_config"]["ipv6_enabled"])
    ''', '''
    has(SERVERS[0], row("a1", ospf_config=dict(OSPF, ipv6_enabled=False),
        isis_config={k: v for k, v in ISIS.items() if k != "ipv6_enabled"},
        protocols=["OSPF", "IS-IS"], ipv6_address="", ipv6_gateway=""))
    ''')
    assert out["ticks"] == [True, True]
    assert out["ospf"] is True and out["isis"] is True


def test_an_address_typed_into_the_table_brings_ospf_to_its_family():
    """As IS-IS does. An OSPF that was turned off for a family with an
    address stays off."""
    out = run_devices('''
    column = next(c for c in range(d.devices_table.columnCount())
                  if d.devices_table.horizontalHeaderItem(c).text() == "IPv6")
    for one in ("a1", "a2"):
        d.devices_table.item(line(one), column).setText("2001:db8:9::" + one[1:]); pump(.1)
    say(ospf={one: device(one)["ospf_config"]["ipv6_enabled"] for one in ("a1", "a2")},
        ipv6=[device(one)["IPv6"] for one in ("a1", "a2")])
    ''', '''
    OFF = dict(ospf_config=dict(OSPF, ipv6_enabled=False), protocols=["OSPF"])
    has(SERVERS[0], row("a1", ipv6_address="", ipv6_gateway="", **OFF), row("a2", vlan="2", **OFF))
    ''')
    assert out["ipv6"] == ["2001:db8:9::1", "2001:db8:9::2"]
    assert out["ospf"] == {"a1": True, "a2": False}
