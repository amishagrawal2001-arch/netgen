"""v0.5.428: OSPF configure / Stop / Start against real FRR 8.5.2 rules.

  F4   Start sent ``no shutdown``, F8 Stop sent ``shutdown``: neither
       exists under ``router ospf`` / ``router ospf6``, so both buttons
       answered 500 for every device.
  F5/F6  ``ospf_config.interface`` is the client's label ("TG 0 - ngt0");
       it was sent to vtysh as it is, so on an untagged port only the
       ``router ospf`` block of a configure or start was applied.
  F12  Stop and Start used the base port of a VLAN device for OSPFv3.
  F13  A device starts with ``ip ospf area`` on its interface (from
       frr.conf.template). FRR then refuses ``network N area A``, without
       a "%", and Stop only ever sent ``no network``: IPv4 OSPF kept
       running while the server reported it stopped.

The tests assert the resulting running-config, see _frr_ospf_model.
"""
from __future__ import annotations

import re

import pytest

from tests._frr_ospf_model import (
    BGP_ISIS_BLOCKS, DEVICE_ID, DEVICE_NAME, V4, V6, ExecResult, FakeFrr,
    join_threads, make_rig, ui_config,
)

BOTH = ["IPv4", "IPv6"]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    yield from make_rig(tmp_path, monkeypatch)


def only(*families, **over):
    return ui_config(ipv4_enabled="IPv4" in families, ipv6_enabled="IPv6" in families, **over)


def configured(rig, *families, **over):
    """A device with OSPF applied, next to BGP and IS-IS."""
    rig.add_device()
    rig.frr.static_blocks = BGP_ISIS_BLOCKS
    # "ngt0", not the label: each test below shows its own bug only.
    resp = rig.configure(only(*(families or BOTH), interface="ngt0", **over))
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    return rig.frr.running_config()


def add_pools(rig, **pools):
    for name, subnet in pools.items():
        assert rig.db.add_route_pool({
            "name": name, "subnet": subnet, "route_count": 2,
            "first_host_ip": "", "last_host_ip": "", "increment_type": "host"})


# ─── The model gives the answers the real FRR gave ───────────────────


def test_model_matches_live_transcripts():
    frr = FakeFrr()
    out = frr.session(f"configure terminal\n{V4}\n shutdown\n network 10.77.0.0/30 area 0\nexit\n"
                      f"{V6}\n no shutdown\nexit\ninterface ngt0\n ipv6 ospf6 area 0.0.0.1\nend")
    assert out.count("% Unknown command") == 2
    assert "Please remove all ip ospf area x.x.x.x commands first." in out
    assert "ngt0 already attached to Area 0.0.0.0" in out
    frr = FakeFrr(template=False)
    out = frr.session(f"configure terminal\n{V4}\n network 10.77.0.0/30 area 0\nexit\n"
                      "interface ngt0\n ip ospf area 0\nexit\ninterface TG 0 - ngt0\n"
                      " ipv6 ospf6 area 0\nexit\ninterface ngt0\nend")
    assert "Please remove all network commands first." in out
    assert out.count("% Unknown command") == 3


# ─── F13: one form, and a refusal without "%" is a failure ───────────


@pytest.mark.parametrize("refusal", [
    "Please remove all ip ospf area x.x.x.x commands first.",
    "Please remove all network commands first.",
    "Must remove previous area config before changing ospf area ",
])
def test_refusal_without_percent_is_an_error(refusal):
    from utils.ospf import _vtysh_output_has_error
    assert _vtysh_output_has_error(f"x(config-router)# network 10.0.0.0/8 area 0\n{refusal}\nx#")


@pytest.mark.parametrize("info", [
    "ngt0 already attached to Area 0.0.0.0", "OSPFv3 is not configured", "[OK]",
    'For this router-id change to take effect run the "clear ipv6 ospf6 process" command',
])
def test_informational_answers_are_not_errors(info):
    from utils.ospf import _vtysh_output_has_error
    assert not _vtysh_output_has_error(f"x(config)# line\n{info}\nx#")


def test_configure_of_a_real_device_uses_the_interface_form(rig):
    """The template's ``ip ospf area`` is there before the first Apply."""
    configured(rig)
    assert rig.frr.refusals() == []
    assert rig.frr.attached("IPv4") == {"ngt0": "0.0.0.0"}
    assert rig.frr.attached("IPv6") == {"ngt0": "0.0.0.0"}


@pytest.mark.parametrize("mixed", [False, True])
def test_configure_converts_the_network_form(rig, mixed):
    """Left by an older server, or by a container without the template line."""
    rig.add_device()
    rig.frr.session("configure terminal\ninterface ngt0\nno ip ospf area 0.0.0.0\nexit\n"
                    f"{V4}\nnetwork 10.77.0.0/30 area 0.0.0.0\nend")
    if mixed:  # accepted while the interface was not in the VRF yet
        rig.frr.ifaces["ngt0"].append("ip ospf area 0.0.0.0")
    del rig.frr.answers[:]
    resp = rig.configure(ui_config())
    assert resp.status_code == 200, resp.get_json()
    assert rig.frr.refusals() == []
    assert rig.frr.attached("IPv4") == {"ngt0": "0.0.0.0"}


def test_area_change_replaces_the_old_area(rig):
    configured(rig)
    resp = rig.configure(ui_config(area_id_ipv4="1", area_id_ipv6="0.0.0.2"))
    assert resp.status_code == 200, resp.get_json()
    assert rig.frr.attached("IPv4") == {"ngt0": "1"}
    assert rig.frr.attached("IPv6") == {"ngt0": "0.0.0.2"}
    before = rig.frr.running_config()
    assert rig.configure(ui_config(area_id_ipv4="0.0.0.1", area_id_ipv6="2")).status_code == 200
    join_threads()
    assert rig.frr.running_config() == before


# ─── F6 / F12: one interface rule for configure ──────────────────────

LABELS = ["ngt0", "TG 0 - ngt0", "TG 0 - Port: ngt0", '"TG 0 - ngt0",', "vlan0", None, ""]


@pytest.mark.parametrize("label", LABELS)
def test_configure_with_ui_label(rig, label):
    rig.add_device()
    resp = rig.configure(ui_config(label))
    assert resp.status_code == 200, resp.get_json()
    assert set(rig.frr.ifaces) == {"lo", "ngt0"}
    assert rig.frr.attached("IPv4") == rig.frr.attached("IPv6") == {"ngt0": "0.0.0.0"}
    assert rig.frr.refusals() == []
    assert rig.row()["ospf_config"]["interface"] == "ngt0"


def test_configure_of_a_device_not_in_the_db_yet(rig):
    resp = rig.configure(ui_config())
    assert resp.status_code == 200, resp.get_json()
    assert rig.frr.attached("IPv6") == {"ngt0": "0.0.0.0"}
    stored = rig.row()["ospf_config"]
    assert stored["interface"] == "ngt0"


def test_configure_without_a_usable_interface_says_so(rig):
    rig.add_device(interface="TG 0")
    before = rig.frr.running_config()
    resp = rig.configure(ui_config("TG 0"), interface="TG 0")
    assert resp.status_code == 500
    assert "interface" in resp.get_json()["error"]
    assert rig.frr.running_config() == before


def test_configure_failure_names_the_reason(rig):
    rig.add_device()
    rig.frr.reject["ip ospf area 0.0.0.0"] = "% Malformed area"
    resp = rig.configure(ui_config())
    assert resp.status_code == 500
    assert "Malformed area" in resp.get_json()["error"]
