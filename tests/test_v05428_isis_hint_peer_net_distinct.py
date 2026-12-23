"""v0.5.428 review follow-up: the Upstream Router Config Hint must never
tell the operator to give the peer router this netgen device's own
IS-IS System ID.

Pre-fix (after the first v0.5.428 change) a default device got a System
ID derived from its loopback with the 3-digit-octet convention
(192.255.0.1 -> 1922.5500.0001), and the hint generator
(utils/upstream_hints._isis_stanza) rendered the PEER's `net` from the
same loopback with the same convention. Both ends ended up with System
ID 1922.5500.0001; routers drop IIHs carrying their own System ID, so
following the hint meant the adjacency never formed. Before v0.5.428
the device ran the fixed 49.0001.0000.0000.0001.00, so the hint's NET
differed and following it worked.

Fix locked in here:
  * The dialog's hint snapshot carries the device's own NET / System ID
    (the same values get_values() sends), per device in scale mode.
  * When the peer NET the hint would render has the device's own System
    ID, the hint derives it from the upstream's own address (the
    device's IPv4 gateway) instead, or emits a placeholder when no
    usable gateway exists.
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

os.environ.setdefault(
    "NETGEN_DB_PATH",
    str(Path(tempfile.gettempdir()) / f"netgen_v05428_isis_hint_{os.getpid()}.db"),
)

_ISIS_IDX = 32  # position of isis_config in AddDeviceDialog.get_values()
_NET_LINE = re.compile(r"(?:set protocols isis net|^\s*net)\s+(\S+)", re.M)


@pytest.fixture(scope="module")
def qapp():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication(sys.argv)


def _sid(net):
    from utils.isis_net import system_id_from_net
    return (system_id_from_net(net) or "").upper()


def _hint_nets(text):
    return _NET_LINE.findall(text)


def _default_isis_dialog():
    """Add Device with the dialog's own defaults (loopback 192.255.0.1,
    IPv4 192.168.0.2/24, gateway 192.168.0.1) and IS-IS enabled."""
    from widgets.add_device_dialog import AddDeviceDialog
    dlg = AddDeviceDialog()
    dlg.iface_input.setText("ens4np0")
    dlg.mac_input.setText("aa:bb:cc:dd:ee:01")
    dlg.ipv4_checkbox.setChecked(True)
    dlg.isis_enable_checkbox.setChecked(True)
    return dlg


def test_default_device_hint_net_differs_from_device_net(qapp):
    from utils.upstream_hints import render_all

    dlg = _default_isis_dialog()
    device_net = dlg.get_values()[_ISIS_IDX]["area_id"]
    assert _sid(device_net) == "1922.5500.0001"  # derived from loopback

    snippets = render_all(dlg._snapshot_for_upstream_hint())
    for vendor, text in snippets.items():
        nets = _hint_nets(text)
        assert nets, f"{vendor}: no IS-IS net line rendered"
        for net in nets:
            assert _sid(net) != _sid(device_net), (
                f"{vendor} hint tells the peer to use the device's own "
                f"System ID: {net} vs device {device_net}"
            )
    # The peer NET comes from the upstream's own address (the gateway).
    assert "set protocols isis net 49.0001.1921.6800.0001.00" in snippets["juniper"]
    dlg.deleteLater()


def test_scale_hint_never_reuses_any_device_system_id(qapp):
    """Count=3 with the default Loopback/IPv4 increments: every device
    gets its own System ID, and no hint `net` may carry any of them."""
    from utils.upstream_hints import render_all

    dlg = _default_isis_dialog()
    dlg.increment_count.setValue(3)
    devs = dlg._snapshot_for_upstream_hint()
    assert isinstance(devs, list) and len(devs) == 3

    device_sids = [d["isis_config"]["system_id"].upper() for d in devs]
    assert len(set(device_sids)) == 3, device_sids  # per-device, like batch Add
    assert device_sids[0] == "1922.5500.0001"

    for vendor, text in render_all(devs).items():
        nets = _hint_nets(text)
        assert nets, vendor
        for net in nets:
            assert _sid(net) not in device_sids, (vendor, net, device_sids)
    dlg.deleteLater()


def test_typed_system_id_keeps_legacy_loopback_hint(qapp):
    """No collision -> unchanged legacy output (peer NET from loopback)."""
    from utils.upstream_hints import render_juniper
    from PyQt5.QtTest import QTest

    dlg = _default_isis_dialog()
    dlg.isis_system_id_input.setEnabled(True)
    QTest.keyClicks(dlg.isis_system_id_input, "AAAA.BBBB.0001")
    s = render_juniper(dlg._snapshot_for_upstream_hint())
    assert "set protocols isis net 49.0001.1922.5500.0001.00" in s
    dlg.deleteLater()


# ─── Renderer (utils/upstream_hints.py) ──────────────────────────────


def _dev(isis_config, gateway="10.0.0.1", loopback="192.255.0.1"):
    return {
        "device_name": "d1", "vlan": "100",
        "ipv4_address": "10.0.0.2", "ipv4_mask": "24",
        "ipv4_gateway": gateway, "loopback_ipv4": loopback,
        "isis_config": dict(isis_config),
    }


@pytest.mark.parametrize("own", [
    {"area_id": "49.0001.1922.5500.0001.00", "system_id": "1922.5500.0001"},
    {"area_id": "49.0001.1922.5500.0001.00"},
    {"system_id": "1922.5500.0001"},
])
def test_renderer_avoids_device_own_system_id(own):
    from utils.upstream_hints import render_all

    for vendor, text in render_all(_dev(own)).items():
        nets = _hint_nets(text)
        assert nets == ["49.0001.0100.0000.0001.00"], (vendor, nets)


def test_renderer_explicit_peer_net_equal_to_own_is_replaced():
    from utils.upstream_hints import render_cisco

    s = render_cisco(_dev({"area_id": "49.0002.1111.2222.3333.00",
                           "isis_net": "49.0002.1111.2222.3333.00"}))
    nets = _hint_nets(s)
    assert len(nets) == 1 and _sid(nets[0]) != "1111.2222.3333"
    assert nets[0] == "49.0002.0100.0000.0001.00"  # keeps the area


def test_renderer_without_usable_gateway_emits_placeholder():
    from utils.upstream_hints import render_juniper

    own = {"area_id": "49.0001.1922.5500.0001.00"}
    for gw in ("", "192.255.0.1"):  # missing / same address as loopback
        s = render_juniper(_dev(own, gateway=gw))
        assert "set protocols isis net 49.0001.<UPSTREAM-SYSTEM-ID>.00" in s, s


def test_renderer_legacy_output_unchanged_without_known_device_net():
    """Configs that do not carry the device's own NET keep the
    historical loopback-derived peer NET (pinned by v0.5.226 tests)."""
    from utils.upstream_hints import render_cisco

    s = render_cisco(_dev({"isis_area": "CORE", "isis_level": "level-2-only"},
                          loopback="192.255.0.42"))
    assert " net 49.0001.1922.5500.0042.00" in s
