"""Edit Device can give a device another card. The client left it in the list
of the former one, and a saved session takes the card from that list: after
the next load, Apply moved the device back."""
from unittest.mock import MagicMock

import pytest
import requests

from tests.test_v05428_bgp_ospf_client_removal import (  # noqa: F401
    BGP, IFACE, REFUSED, SERVER, _edit_device, _response, env, isis_env, quiet)


CARD = "TG 0 - ens9f1"


def in_lists(env):
    return {card: [d["Device Name"] for d in devices] for card, devices in env.tab.main_window.all_devices.items()}


@pytest.mark.parametrize("typed", ["TG 0 - ens9f1", "ens9f1", "Port: ens9f1", "TG 0 - Port: ens9f1"])
def test_the_device_goes_to_the_list_of_its_new_card(env, monkeypatch, typed):  # noqa: F811
    device = BGP.add(env)
    BGP.add(env, name="dev2", device_id="d-2")
    _edit_device(env, monkeypatch, BGP, lambda d: d.iface_input.setText(typed))
    assert in_lists(env) == {IFACE: ["dev2"], CARD: ["dev1"]}
    assert device["Interface"] == CARD
    # the last one leaves no empty list
    _edit_device(env, monkeypatch, BGP, lambda d: d.iface_input.setText(IFACE))
    assert sorted(in_lists(env)[IFACE]) == ["dev1", "dev2"] and len(in_lists(env)) == 1


def test_any_other_change_leaves_it_where_it_is(env, monkeypatch):      # noqa: F811
    BGP.add(env)
    before = env.tab.main_window.all_devices[IFACE]
    _edit_device(env, monkeypatch, BGP, lambda d: d.vlan_input.setText("77"))
    assert env.tab.main_window.all_devices[IFACE] is before and in_lists(env) == {IFACE: ["dev1"]}


def reload(env, monkeypatch, **cards):
    """F5, or an event of the server, which has {device: card}."""
    def get(url, **_kw):
        if url != f"{SERVER}/api/device/database/devices":
            raise REFUSED
        return _response(200, [{"device_id": device_id.replace("_", "-"), "interface": card, "Status": "Running"}
                               for device_id, card in cards.items()])

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(env.tab, "_ensure_sse_worker", lambda: None)
    # As in test_v05428_isis_client_failure_reports: a nested event loop would
    # delete the tabs of earlier tests. The reload also waits for its thread.
    monkeypatch.setattr("PyQt5.QtCore.QEventLoop", MagicMock)
    env.tab.reload_devices_from_server()


@pytest.mark.parametrize("alone", [True, False])
def test_a_reload_before_apply_does_not_list_it_twice(env, monkeypatch, alone):     # noqa: F811
    """The server still has it on the former card. That row came in as a second
    device, and Apply took the first of the two."""
    device = BGP.add(env)
    others = {} if alone else {"d_2": "ngt1"}
    if not alone:
        BGP.add(env, name="dev2", device_id="d-2")
    _edit_device(env, monkeypatch, BGP, lambda d: d.iface_input.setText(CARD))
    there = in_lists(env)
    assert there[CARD] == ["dev1"]
    reload(env, monkeypatch, d_1="ngt1", **others)
    assert in_lists(env) == there and device["_needs_apply"]
    # after Apply the server has it there as well
    device.pop("_needs_apply")
    reload(env, monkeypatch, d_1="ens9f1", **others)
    assert in_lists(env) == there and env.tab.main_window.all_devices[CARD] == [device]


def test_a_device_that_another_client_moved_is_moved_here(env, monkeypatch):       # noqa: F811
    device = BGP.add(env)
    other_server = BGP.add(env, name="same id", iface="TG 1 - ngt1")
    reload(env, monkeypatch, d_1="ens9f1")
    assert env.tab.main_window.all_devices == {CARD: [device], "TG 1 - ngt1": [other_server]}
    assert device["Interface"] == CARD and device["Status"] == "Running" and "Status" not in other_server
