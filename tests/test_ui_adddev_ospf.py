"""OSPF and the address families that a device has: with an address that comes
later, and for each device of a batch."""
from tests.devices_window import run_devices
from tests.test_ui_devdialogs_add_device import run as run_add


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


def test_each_device_of_a_batch_has_the_families_that_were_ticked():
    """OSPF came on for a family that was unticked, and stayed off for the
    devices that get their address by DHCP."""
    out = run_add("""
def flags(todo):
    w.all_devices.clear()
    add(lambda dialog: (todo(dialog), dialog.ok_button.click()))
    return [[d["ospf_config"]["ipv4_enabled"], d["ospf_config"]["ipv6_enabled"]] for d in devices()]
def both(d):
    d.ipv6_checkbox.setChecked(True); d.ospf_enable_checkbox.setChecked(True); d.increment_count.setValue(2)
def only_ipv4(d):
    both(d); d.ospf_toggle_ipv6.click()
def client(d):
    d.ospf_enable_checkbox.setChecked(True); d.dhcp_enable_checkbox.setChecked(True)
    d.dhcp_mode_combo.setCurrentText("Client"); d.increment_count.setValue(2)
say(both=flags(both), only_ipv4=flags(only_ipv4), client=flags(client))
""")
    assert out["both"] == [[True, True]] * 2
    assert out["only_ipv4"] == [[True, False]] * 2
    assert out["client"] == [[True, False]] * 2
