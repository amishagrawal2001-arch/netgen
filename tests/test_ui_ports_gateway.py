"""A device that has an address and no gateway stays without a gateway."""
import pytest

pytest.importorskip("PyQt5")
from tests.adddev_dialog import dialog, fill, values  # noqa: E402
from tests.devices_window import run_devices  # noqa: E402


def test_edit_device_adds_no_gateway():
    out = run_devices("""
    gateways = lambda box: [box.ipv4_gateway_input.text(), box.ipv6_gateway_input.text()]
    seen = []
    def off_and_on(box):
        seen.append(gateways(box))
        for tick in (box.ipv4_checkbox, box.ipv6_checkbox): tick.setChecked(False); tick.setChecked(True)
        seen.append(gateways(box))
    edit("a1", off_and_on)
    say(seen=seen, kept=[device("a1").get("IPv4 Gateway"), device("a1").get("IPv6 Gateway")])
    edit("a2", lambda box: (box.ipv6_checkbox.setChecked(True), say(new=[box.ipv6_input.text(), *gateways(box)])))
    """, """
    has(SERVERS[0], row("a1", ipv4_gateway="", ipv6_gateway=""),
        row("a2", iface="enp160s0f0np0", ipv4_gateway="", ipv6_address="", ipv6_gateway=""))
    """)
    assert out["seen"] == [["", ""], ["", ""]] and not any(out["kept"])
    # A family that is new gets all its defaults.
    assert out["new"] == ["2001:db8::2", "", "2001:db8::1"]


def test_add_device_keeps_an_empty_gateway():
    box = dialog(ipv6_checkbox=True, ipv4_gateway_input="", ipv6_gateway_input="")
    for tick in ("ipv4_checkbox", "ipv6_checkbox"):
        fill(box, **{tick: False}); fill(box, **{tick: True})
    got = values(box)
    assert (got["ipv4"], got["ipv4_gateway"], got["ipv6_gateway"]) == ("192.168.0.2", "", "")
