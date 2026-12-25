"""The tick or the mode in the window decides whether an address or a port
counts, and both engines send the same.

They don't read the same: DPDK (tx_worker) counts when the count is 2 or more,
Scapy only with the tick or the mode too. A stream saved with count 64 and the
tick off counted with DPDK and not with Scapy. Then the count decided for both,
so that an Increment that was switched off came back at Save. Now what is off
is saved with the count 1.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


def _normalize(stream_details):
    """Call the module-level normalizer directly — no Qt needed."""
    from widgets.stream_dialog import _normalize_increment_flags
    _normalize_increment_flags(stream_details)
    return stream_details


# ----- UDP --------------------------------------------------------------

def test_a_count_without_the_tick_is_1():
    """The increment that was switched off came back after Save."""
    sd = {"protocol_data": {"udp": {
        "udp_source_port_count": "64",
        "udp_increment_source_port": False,
    }}}
    _normalize(sd)
    udp = sd["protocol_data"]["udp"]
    assert (udp["udp_increment_source_port"], udp["udp_source_port_count"]) == (False, "1")


def test_a_count_of_an_old_stream_without_a_tick_counts():
    sd = {"protocol_data": {"udp": {"udp_source_port_count": "64"},
                            "ipv4": {"ipv4_source_increment_count": "16"}}}
    _normalize(sd)
    assert sd["protocol_data"] == {
        "udp": {"udp_source_port_count": "64", "udp_increment_source_port": True,
                "udp_increment_destination_port": False},
        "ipv4": {"ipv4_source_increment_count": "16", "ipv4_source_mode": "Increment"}}


def test_udp_count_1_forces_checkbox_false():
    """Inverse: count=1 with checkbox=True is a no-op cycle. Normalize
    to checkbox=False so DPDK + scapy agree the stream doesn't cycle."""
    sd = {"protocol_data": {"udp": {
        "udp_destination_port_count": "1",
        "udp_increment_destination_port": True,
    }}}
    _normalize(sd)
    assert sd["protocol_data"]["udp"]["udp_increment_destination_port"] is False


def test_udp_dst_both_directions():
    sd = {"protocol_data": {"udp": {
        "udp_source_port_count": "64",
        "udp_increment_source_port": True,
        "udp_destination_port_count": "32",
        "udp_increment_destination_port": False,
    }}}
    _normalize(sd)
    udp = sd["protocol_data"]["udp"]
    assert (udp["udp_increment_source_port"], udp["udp_source_port_count"]) == (True, "64")
    assert (udp["udp_increment_destination_port"], udp["udp_destination_port_count"]) == (False, "1")


# ----- TCP --------------------------------------------------------------

def test_tcp_src_without_the_tick():
    sd = {"protocol_data": {"tcp": {
        "tcp_source_port_count": "16",
        "tcp_increment_source_port": False,
    }}}
    _normalize(sd)
    assert sd["protocol_data"]["tcp"] == {
        "tcp_source_port_count": "1", "tcp_increment_source_port": False,
        "tcp_increment_destination_port": False}


def test_tcp_dst_count_one_demotes_checkbox():
    sd = {"protocol_data": {"tcp": {
        "tcp_destination_port_count": "1",
        "tcp_increment_destination_port": True,
    }}}
    _normalize(sd)
    assert sd["protocol_data"]["tcp"]["tcp_increment_destination_port"] is False


# ----- VLAN -------------------------------------------------------------

def test_vlan_without_the_tick():
    sd = {"protocol_data": {"vlan": {
        "vlan_increment_count": "8",
        "vlan_increment": False,
    }}}
    _normalize(sd)
    assert sd["protocol_data"]["vlan"] == {"vlan_increment_count": "1", "vlan_increment": False}


def test_vlan_count_one_demotes_checkbox():
    sd = {"protocol_data": {"vlan": {
        "vlan_increment_count": "1",
        "vlan_increment": True,
    }}}
    _normalize(sd)
    assert sd["protocol_data"]["vlan"]["vlan_increment"] is False


# ----- IPv4/v6/MAC: combo with Fixed/Increment/Decrement ----------------

def test_ipv4_src_that_is_fixed_is_one_address():
    sd = {"protocol_data": {"ipv4": {
        "ipv4_source_increment_count": "16",
        "ipv4_source_mode": "Fixed",
    }}}
    _normalize(sd)
    assert sd["protocol_data"]["ipv4"] == {
        "ipv4_source_mode": "Fixed", "ipv4_source_increment_count": "1"}


def test_ipv4_dst_that_is_fixed_is_one_address():
    sd = {"protocol_data": {"ipv4": {
        "ipv4_destination_increment_count": "4",
        "ipv4_destination_mode": "Fixed",
    }}}
    _normalize(sd)
    assert sd["protocol_data"]["ipv4"] == {
        "ipv4_destination_mode": "Fixed", "ipv4_destination_increment_count": "1"}


def test_ipv4_decrement_mode_preserved():
    """Don't override an explicit Decrement choice with count >= 2.
    User chose Decrement — they meant it."""
    sd = {"protocol_data": {"ipv4": {
        "ipv4_source_increment_count": "16",
        "ipv4_source_mode": "Decrement",
    }}}
    _normalize(sd)
    assert sd["protocol_data"]["ipv4"]["ipv4_source_mode"] == "Decrement"


def test_ipv4_increment_mode_with_count_1_preserved():
    """count=1 with mode=Increment is a no-op cycle, not a bug.
    Leave mode alone — only the count drives engine behavior."""
    sd = {"protocol_data": {"ipv4": {
        "ipv4_source_increment_count": "1",
        "ipv4_source_mode": "Increment",
    }}}
    _normalize(sd)
    assert sd["protocol_data"]["ipv4"]["ipv4_source_mode"] == "Increment"


def test_ipv6_that_is_fixed_is_one_address():
    sd = {"protocol_data": {"ipv6": {
        "ipv6_destination_increment_count": "32",
        "ipv6_destination_mode": "Fixed",
    }}}
    _normalize(sd)
    assert sd["protocol_data"]["ipv6"] == {
        "ipv6_destination_mode": "Fixed", "ipv6_destination_increment_count": "1"}


def test_a_mac_that_is_fixed_is_one_address():
    sd = {"protocol_data": {"mac": {
        "mac_destination_count": "256",
        "mac_destination_mode": "Fixed",
    }}}
    _normalize(sd)
    assert sd["protocol_data"]["mac"] == {
        "mac_destination_mode": "Fixed", "mac_destination_count": "1"}


# ----- Defensive --------------------------------------------------------

def test_missing_protocol_data_safe():
    """Defensive: stream config without protocol_data key shouldn't
    raise. Common for fresh streams in test scaffolding."""
    sd = {}
    _normalize(sd)
    assert sd == {}


def test_missing_proto_section_safe():
    """udp/tcp/vlan section absent → no-op."""
    sd = {"protocol_data": {"ipv4": {"ipv4_source": "10.0.0.1"}}}
    _normalize(sd)
    assert sd["protocol_data"] == {"ipv4": {"ipv4_source": "10.0.0.1"}}


def test_garbage_count_coerced_to_one():
    """Non-numeric count = treat as 1 = cycling off."""
    sd = {"protocol_data": {"udp": {
        "udp_source_port_count": "bogus",
        "udp_increment_source_port": True,
    }}}
    _normalize(sd)
    assert sd["protocol_data"]["udp"]["udp_increment_source_port"] is False


def test_empty_string_count_coerced_to_one():
    sd = {"protocol_data": {"udp": {
        "udp_source_port_count": "",
        "udp_increment_source_port": True,
    }}}
    _normalize(sd)
    assert sd["protocol_data"]["udp"]["udp_increment_source_port"] is False


# ----- Real dialog round-trip ------------------------------------------

COUNTERS = {     # tick, count, and where they are stored
    ("udp", "udp_increment_source_port", "udp_source_port_count"):
        ("udp_increment_source_checkbox", "udp_source_increment_count"),
    ("udp", "udp_increment_destination_port", "udp_destination_port_count"):
        ("udp_increment_destination_checkbox", "udp_destination_increment_count"),
    ("tcp", "tcp_increment_source_port", "tcp_source_port_count"):
        ("increment_tcp_source_checkbox", "tcp_source_increment_count"),
    ("tcp", "tcp_increment_destination_port", "tcp_destination_port_count"):
        ("increment_tcp_destination_checkbox", "tcp_destination_increment_count"),
    ("vlan", "vlan_increment", "vlan_increment_count"):
        ("vlan_increment_checkbox", "vlan_increment_count"),
}


def test_full_dialog_roundtrip_normalizes(qapp):
    """What is ticked in the window counts, and nothing else does."""
    from utils.dpdk_tx_worker import _resolve_count_flags
    from widgets.stream_dialog import AddStreamDialog
    d = AddStreamDialog(parent=None, interface="eth0")

    def stored():
        pd = d.get_stream_details()["protocol_data"]
        return {(pd[proto][tick], pd[proto][count]) for proto, tick, count in COUNTERS}
    for tick, count in COUNTERS.values():
        getattr(d, tick).setChecked(True)
        getattr(d, count).setText("64")
    d.source_mode_dropdown.setCurrentText("Increment")
    d.source_increment_count.setText("16")
    assert stored() == {(True, "64")}
    assert _resolve_count_flags(d.get_stream_details()) == [
        "--src-ip-count", "16", "--src-port-count", "64", "--dst-port-count", "64"]
    for tick, _count in COUNTERS.values():
        getattr(d, tick).setChecked(False)
    d.source_mode_dropdown.setCurrentText("Fixed")
    assert stored() == {(False, "1")}
    assert _resolve_count_flags(d.get_stream_details()) == []


# ----- qapp fixture (mirrors other dialog tests) ----------------------

import os
import pytest

@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app
