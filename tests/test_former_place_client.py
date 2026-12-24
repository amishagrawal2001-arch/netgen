"""Edit Device can give a device another card. The client left it in the list
of the former one, and a saved session takes the card from that list: after
the next load, Apply moved the device back."""
import pytest

from tests.test_v05428_bgp_ospf_client_removal import BGP, IFACE, _edit_device, env, isis_env, quiet  # noqa: F401


def in_lists(env):
    return {card: [d["Device Name"] for d in devices] for card, devices in env.tab.main_window.all_devices.items()}


@pytest.mark.parametrize("typed", ["TG 1 - ens9f1", "ens9f1", "Port: ens9f1"])
def test_the_device_goes_to_the_list_of_its_new_card(env, monkeypatch, typed):  # noqa: F811
    device = BGP.add(env)
    BGP.add(env, name="dev2", device_id="d-2")
    tg = IFACE.split(" - ")[0]
    typed = typed.replace("TG 1", tg)
    _edit_device(env, monkeypatch, BGP, lambda d: d.iface_input.setText(typed))
    assert in_lists(env) == {IFACE: ["dev2"], f"{tg} - ens9f1": ["dev1"]}
    assert device["Interface"] == f"{tg} - ens9f1"
    # the last one leaves no empty list
    _edit_device(env, monkeypatch, BGP, lambda d: d.iface_input.setText(IFACE))
    assert sorted(in_lists(env)[IFACE]) == ["dev1", "dev2"] and len(in_lists(env)) == 1


def test_any_other_change_leaves_it_where_it_is(env, monkeypatch):      # noqa: F811
    BGP.add(env)
    before = env.tab.main_window.all_devices[IFACE]
    _edit_device(env, monkeypatch, BGP, lambda d: d.vlan_input.setText("77"))
    assert env.tab.main_window.all_devices[IFACE] is before and in_lists(env) == {IFACE: ["dev1"]}
