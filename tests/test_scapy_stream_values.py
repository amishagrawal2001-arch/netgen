"""A stream whose rate or VLAN can't be used was started with Scapy: nothing
was sent, or it was sent without a tag, and only the log of the server said so.
With DPDK the start said why. Now it does so with both."""
import pytest

from multithreaded_traffic_gen import calculate_interval
from utils.dpdk_tx_worker import wrong_value

import tests.admin_console_host  # noqa: F401  sets the database before the server's import
import run_tgen_server as srv

PPS, MBPS, LOAD = "Packets Per Second (PPS)", "Bit Rate (Mbps)", "Load (%)"


def stream(**more):
    return {"name": "s", "enabled": True, "stream_id": "s1", "L3": "IPv4", "L4": "UDP", "frame_size": 200,
            "stream_rate_type": PPS, "stream_pps_rate": 100, **more}


def why(**more):
    return srv._why_not_built(stream(**more), "eth0")


@pytest.mark.parametrize("more", [
    {}, {"stream_rate_type": "Line Rate", "stream_pps_rate": None},
    {"stream_rate_type": MBPS, "stream_bit_rate": "0.5"},
    {"stream_rate_type": LOAD, "stream_load_percentage": "0.5"},
    {"VLAN": "Tagged", "protocol_data": {"vlan": {"vlan_id": 4094}}},
    {"VLAN": "Untagged", "protocol_data": {"vlan": {"vlan_id": 5000}}},     # left from before
])
def test_these_can_be_sent(more):
    assert why(**more) is None
    interval, batch = calculate_interval(stream(**more)["stream_rate_type"], stream(**more))
    assert batch > 0


@pytest.mark.parametrize("more, says", [
    ({"stream_pps_rate": None}, "The stream has no PPS. Enter a number above 0."),
    ({"stream_pps_rate": 0}, "PPS '0' can't be used. Enter a number above 0."),
    ({"stream_rate_type": MBPS}, "The stream has no Bit Rate. Enter a number above 0."),
    ({"stream_rate_type": "fast"}, "The rate type 'fast' is not known."),
    ({"VLAN": "Tagged", "protocol_data": {"vlan": {"vlan_id": 5000}}},
     "The VLAN ID '5000' can't be used. Enter a number from 1 to 4094."),
])
def test_these_say_why_not(more, says):
    assert why(**more) == says


def test_a_start_is_refused_with_the_reason():
    with srv.app.test_client() as client:
        said = client.post("/api/traffic/start", json={"streams": {"lo": [stream(stream_pps_rate=None)]}})
    assert said.status_code == 409
    assert said.json["error"] == "s: The stream has no PPS. Enter a number above 0."
    assert said.json["started_streams"] == []


def test_dpdk_says_the_same_of_a_vlan():
    macs = {"mac_source_address": "02:00:00:00:00:01", "mac_destination_address": "02:00:00:00:00:02"}
    ips = {"ipv4_source": "10.0.0.1", "ipv4_destination": "10.0.0.2"}
    for vid, says in ((5000, "The VLAN ID '5000' can't be used. Enter a number from 1 to 4094"), (7, None)):
        assert wrong_value(stream(VLAN="Tagged", protocol_data={
            "mac": macs, "ipv4": ips, "vlan": {"vlan_id": vid}})) == says


@pytest.mark.parametrize("rate, size, pps", [
    ({"stream_rate_type": MBPS, "stream_bit_rate": "0.5"}, 230, 250),
    ({"stream_rate_type": "Bit Rate (bps)", "stream_bit_rate": "100"}, 230, 1),     # one is the least
    ({"stream_rate_type": MBPS, "stream_bit_rate": 100}, 1230, 10000),
])
def test_small_rates_are_not_zero(rate, size, pps):
    interval, batch = calculate_interval(rate["stream_rate_type"], stream(frame_size=size, **rate))
    assert batch / interval == pytest.approx(pps)


@pytest.mark.parametrize("short, value, pps", [
    ("pps", {"stream_pps_rate": 10}, 10), ("mbps", {"stream_bit_rate": 2}, 1000),
    ("bitrate", {"stream_bit_rate": 2}, 1000), ("Bit Rate", {"stream_bit_rate": 2}, 1000),
    ("bps", {"stream_bit_rate": 2_000_000}, 1000),
])
def test_a_short_name_of_a_rate_type_is_not_line_rate(short, value, pps):
    """Scapy knew only the long names, and sent as fast as it could with others"""
    one = stream(stream_rate_type=short, frame_size=230, **{"stream_pps_rate": None, **value})
    assert srv._why_not_built(one, "eth0") is None
    interval, batch = calculate_interval(short, one)
    assert batch / interval == pytest.approx(pps)


def test_both_engines_know_the_same_rate_types():
    from multithreaded_traffic_gen import _RATE_TYPES
    from utils.dpdk_tx_worker import wrong_rate
    for name in _RATE_TYPES:
        assert wrong_rate(stream(stream_rate_type=name, stream_bit_rate=1, stream_load_percentage=1)) is None, name
        assert calculate_interval(name, stream(
            stream_rate_type=name, stream_bit_rate=1, stream_load_percentage=1))[1] > 0
    for name in ("line", "Line Rate", "line-rate"):
        assert calculate_interval(name, stream(stream_rate_type=name))[0] == 0


def test_a_rate_type_that_is_not_known_sends_nothing():
    assert calculate_interval("fast", stream(stream_rate_type="fast")) == (1.0, 0)
    assert calculate_interval("pps", stream(stream_rate_control="odd")) == (1.0, 0)
