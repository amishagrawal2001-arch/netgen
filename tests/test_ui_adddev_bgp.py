"""Add Device: iBGP or eBGP is chosen, and a protocol runs only on the
address families that the device has."""
import pytest

from tests.adddev_dialog import dialog, fill, refused, values


def bgp(box):
    got = values(box)["bgp"]
    return got["mode"], got["bgp_asn"], got["bgp_remote_asn"]


def test_the_type_is_what_was_chosen():
    """It was what the list of protocols showed at the end."""
    for first in ("ospf_enable_checkbox", "bgp_enable_checkbox"):
        box = dialog(**{first: True, "bgp_enable_checkbox": True, "isis_enable_checkbox": True})
        assert bgp(box) == ("iBGP", "65000", "65000")
    fill(box, bgp_local_as_input="65010")
    assert bgp(box) == ("iBGP", "65010", "65010")
    assert not box.bgp_remote_as_input.isEnabled()
    assert refused(box) == ""


def test_ebgp_proposes_another_as_and_keeps_what_was_there():
    box = dialog(bgp_enable_checkbox=True, bgp_local_as_input="65010")
    box.set_bgp_type("eBGP")
    assert bgp(box) == ("eBGP", "65010", "65011")
    fill(box, bgp_remote_as_input="65020", ospf_enable_checkbox=True)
    assert bgp(box) == ("eBGP", "65010", "65020")
    box.set_bgp_type("iBGP")
    assert bgp(box) == ("iBGP", "65010", "65010")
    box.set_bgp_type("eBGP")
    assert bgp(box) == ("eBGP", "65010", "65020")
    assert refused(box) == ""


def test_ebgp_at_the_last_as_number_stays_in_range():
    box = dialog(bgp_enable_checkbox=True, bgp_local_as_input="4294967295")
    box.set_bgp_type("eBGP")
    assert 1 <= int(box.bgp_remote_as_input.text()) < 4294967295


def test_a_type_that_does_not_fit_the_numbers_is_refused():
    box = dialog(bgp_enable_checkbox=True)
    box.set_bgp_type("eBGP")
    fill(box, bgp_remote_as_input="065000")
    said = refused(box)
    assert "eBGP is between two different AS numbers" in said and "both 65000" in said
    # The dialog does not let this happen, but Edit fills in what it finds.
    box = dialog(bgp_enable_checkbox=True)
    box.bgp_remote_as_input.setText("65020")
    said = refused(box)
    assert "iBGP is inside one AS" in said and "Choose eBGP" in said


def test_the_remote_loopbacks_are_for_use_loopback():
    box = dialog(bgp_enable_checkbox=True)
    assert not box.bgp_remote_loopback_ip_input.isEnabled()
    fill(box, bgp_use_loopback_checkbox=True)
    assert box.bgp_remote_loopback_ip_input.isEnabled() and box.bgp_remote_loopback_ipv6_input.isEnabled()


@pytest.mark.parametrize("protocol", ["bgp", "ospf", "isis"])
def test_a_family_the_device_does_not_have_is_off(protocol):
    box = dialog(**{f"{protocol}_enable_checkbox": True})
    ipv4, ipv6 = (getattr(box, f"{protocol}_toggle_{ip}") for ip in ("ipv4", "ipv6"))
    assert (ipv4.isChecked(), ipv6.isChecked(), ipv6.isEnabled()) == (True, False, False)
    assert "Tick IPv6 under Addresses" in ipv6.toolTip()
    assert not values(box)[protocol].get("ipv6_enabled")
    # It comes on with the address, unless the user turned it off.
    fill(box, ipv6_checkbox=True)
    assert ipv6.isChecked() and ipv6.isEnabled() and "Addresses" not in ipv6.toolTip()
    assert values(box)[protocol]["ipv6_enabled"] is True
    ipv6.click()
    fill(box, ipv6_checkbox=False)
    fill(box, ipv6_checkbox=True)
    assert not ipv6.isChecked() and ipv6.isEnabled()
    assert values(box)[protocol]["ipv6_enabled"] is False


def test_a_dhcp_client_has_the_families_it_asks_for():
    box = dialog(ospf_enable_checkbox=True, dhcp_enable_checkbox=True, dhcp_mode_combo="Client")
    ospf = values(box)["ospf"]
    assert (ospf["ipv4_enabled"], ospf["ipv6_enabled"]) == (True, False)
    assert "under DHCP" in box.ospf_toggle_ipv6.toolTip()
    fill(box, dhcp_ipv4_enabled_checkbox=False, dhcp_ipv6_enabled_checkbox=True)
    ospf = values(box)["ospf"]
    assert (ospf["ipv4_enabled"], ospf["ipv6_enabled"]) == (False, True)
    assert refused(box) == ""


@pytest.mark.parametrize("protocol, name", [("bgp", "BGP"), ("ospf", "OSPF")])
def test_a_protocol_without_any_address_is_refused(protocol, name):
    box = dialog(**{f"{protocol}_enable_checkbox": True, "ipv4_checkbox": False})
    assert f"{name} needs an address" in refused(box)


def test_client_and_back_gives_everything_back():
    """IPv4 and BGP stayed off, and IPv6 came on."""
    box = dialog(bgp_enable_checkbox=True, ipv4_input="10.0.0.2", ipv4_gateway_input="10.0.0.1",
                 loopback_ipv4_input="192.0.2.9", dhcp_enable_checkbox=True)
    before = values(box)
    fill(box, dhcp_mode_combo="Client")
    client = values(box)
    assert (client["ipv4"], client["loopback_ipv4"], client["bgp"]) == ("", "", None)
    assert not box.ipv4_checkbox.isEnabled() and not box.bgp_enable_checkbox.isEnabled()
    fill(box, dhcp_mode_combo="Server")
    assert values(box) == before
    fill(box, dhcp_mode_combo="Client", dhcp_enable_checkbox=False)
    assert values(box) == {**before, "dhcp": None}
    assert box.ipv4_checkbox.isEnabled() and box.bgp_enable_checkbox.isEnabled()


def test_client_and_back_adds_nothing():
    """The empty gateway came back as 192.168.0.1, which was then refused, and
    the tunnel lost its local endpoint."""
    box = dialog(ipv4_input="10.0.0.2", ipv4_gateway_input="", loopback_ipv4_input="",
                 vxlan_enable_checkbox=True, dhcp_enable_checkbox=True, vxlan_local_ip_input="10.0.0.2")
    before, tunnel = values(box), box.get_vxlan_config()
    assert before["ipv4_gateway"] == before["loopback_ipv4"] == ""
    fill(box, dhcp_mode_combo="Client", dhcp_enable_checkbox=False)
    assert values(box) == {**before, "dhcp": None}
    assert box.get_vxlan_config() == tunnel and refused(box) == ""

    box = dialog(loopback_ipv4_input="192.0.2.9", vxlan_enable_checkbox=True, dhcp_enable_checkbox=True)
    fill(box, dhcp_mode_combo="Client")
    fill(box, dhcp_mode_combo="Server")
    assert box.get_vxlan_config()["local_ip"] == "192.0.2.9"


def test_what_is_emptied_stays_empty():
    """The next tick of any protocol filled it in again."""
    box = dialog(dhcp_enable_checkbox=True, dhcp_ipv6_enabled_checkbox=True, dhcp_gateway_route_input="",
                 dhcp6_server_ip_input="", ipv4_gateway_input="")
    fill(box, ospf_enable_checkbox=True, dhcp_ipv6_enabled_checkbox=False)
    fill(box, dhcp_ipv6_enabled_checkbox=True, dhcp_mode_combo="Client")
    fill(box, dhcp_mode_combo="Server", ipv4_checkbox=False)
    fill(box, ipv4_checkbox=True)
    got = values(box)
    assert got["dhcp"]["gateway_route"] == got["dhcp"]["ipv6_server_ip"] == got["ipv4_gateway"] == ""
    assert got["dhcp"]["pool_start"] == "172.16.30.10" and got["dhcp"]["ipv6_pool_start"] == "2001:db8::100"
    assert refused(box) == ""


@pytest.mark.parametrize("protocol, name", [("bgp", "BGP"), ("ospf", "OSPF"), ("isis", "IS-IS")])
def test_a_protocol_without_any_family_is_refused(protocol, name):
    """BGP was left out without a word."""
    box = dialog(**{f"{protocol}_enable_checkbox": True})
    getattr(box, f"{protocol}_toggle_ipv4").click()
    assert f"neither is ticked under {name}" in refused(box)
    fill(box, ipv6_checkbox=True)       # which brings its family
    assert refused(box) == ""


def test_vxlan_has_its_defaults_as_soon_as_it_is_ticked():
    """They came only when its fields were looked at."""
    box = dialog(ospf_enable_checkbox=True, vxlan_enable_checkbox=True)
    assert refused(box) == ""
    config = box.get_vxlan_config()
    assert config["local_ip"] == "192.255.0.1" and config["remote_peers"] == ["192.168.250.1"]
