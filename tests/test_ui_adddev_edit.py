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
