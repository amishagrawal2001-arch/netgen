"""What the server sends for a stream is what the window says: the payload, the
TCP flags, the destination of an ARP request, a part of the speed of the port.
And when it can't send at all, Start says why."""
import os
import tempfile
import types

import pytest

pytest.importorskip("flask")
pytest.importorskip("scapy")
os.environ.setdefault("NETGEN_DB_PATH", os.path.join(tempfile.mkdtemp(), "n.db"))
import multithreaded_traffic_gen as gen     # noqa: E402
import run_tgen_server as server        # noqa: E402
from tests.test_rx_counts_its_own_stream import ONE, receiver       # noqa: E402,F401
from tests.test_ui_addstream1_loss_mark import (     # noqa: E402,F401
    IPV6, SEL, TCP, all_by_scapy, on_wire)
from tests.test_ui_dpdkpy2_sender import STREAM as FOR_DPDK, lab    # noqa: E402,F401
from tests.test_ui_dpdkpy2_server import api        # noqa: E402,F401
from tests.test_ui_exact_numbers import STREAM, numbers, sender     # noqa: E402,F401


def with_pattern(more, text="DE AD BEEF"):
    data = {**STREAM["protocol_data"], **more.get("protocol_data", {})}
    return {**more, "Payload": "Pattern",
            "protocol_data": {**data, "payload": {"payload_data": text}}}


HEADERS = {"udp": ({}, 42), "tcp": (TCP, 54), "ipv6": (IPV6, 62), "icmp": ({"L4": "ICMP"}, 42),
           "rocev2": ({"L4": "RoCEv2"}, 54)}


@pytest.mark.parametrize("kind", HEADERS)
def test_the_pattern_fills_the_frame(on_wire, kind):    # noqa: F811
    """The text stood under another name than the one that was read: zeros."""
    more, headers = HEADERS[kind]
    frame = on_wire(frame_size=128, flow_tracking_enabled=False, **with_pattern(more))[0]
    payload = frame[headers:124 - 4 * (kind == "rocev2")]      # it ends with a CRC
    assert payload == (bytes.fromhex("deadbeef") * 40)[:len(payload)]
    assert len(frame) == 124


def test_the_payload_is_zeros_when_no_pattern_is_chosen(on_wire):       # noqa: F811
    more = {**with_pattern({}), "Payload": "None"}
    frame = on_wire(frame_size=128, flow_tracking_enabled=False, **more)[0]
    assert frame[42:] == bytes(82)


@pytest.mark.parametrize("kind, selector, size", [
    ("udp", {}, 64), ("udp", {}, 85), ("udp", {}, 128), ("tcp", SEL, 64), ("tcp", SEL, 128),
    ("rocev2", {}, 85), ("rocev2", {}, 128)])
def test_the_loss_is_measured_with_a_pattern_too(
        on_wire, receiver, monkeypatch, kind, selector, size):     # noqa: F811
    """There are no zeros at the end to write the mark over."""
    from scapy.all import Ether
    import scapy.contrib.roce       # noqa: F401  as the Scapy sender does
    more, headers = HEADERS[kind]
    frames = on_wire(frame_size=size, **with_pattern(more))
    assert {len(frame) for frame in frames} == {size - 4}
    if size == 128:
        assert frames[0][headers:].startswith(b"[" + ONE.encode() + b"#0]")
        assert b"\xde\xad\xbe\xef" * 3 in frames[0]
    sniffer, count = receiver(ONE, **selector)
    for frame in frames:
        sniffer.gets(Ether(frame))
    assert count() == 200
    all_by_scapy(monkeypatch)
    assert frames == on_wire(frame_size=size, **with_pattern(more))


@pytest.mark.parametrize("text, flags", [
    ("ACK, SYN", "SA"), ("SYN, ACK, PSH", "SPA"), ("SYN+ACK", "SA"), ("FIN ACK URG", "FAU"),
    ("ACK", "A"), ("", "S")])
def test_all_the_flags_are_sent(on_wire, text, flags):      # noqa: F811
    """Of "ACK, SYN" only SYN was sent: "ACK," was not known."""
    from scapy.all import Ether, TCP as Tcp
    data = {**TCP["protocol_data"], "tcp": {**TCP["protocol_data"]["tcp"], "tcp_flags": text}}
    frame = on_wire(frame_size=128, L4="TCP", protocol_data=data)[0]
    assert set(str(Ether(frame)[Tcp].flags)) == set(flags)


@pytest.mark.parametrize("typed, sent", [
    ("00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"), ("", "ff:ff:ff:ff:ff:ff"),
    ("02:00:00:00:00:09", "02:00:00:00:00:09")])
def test_an_arp_request_goes_to_all(on_wire, typed, sent):      # noqa: F811
    from scapy.all import ARP, Ether
    data = {"mac": {"mac_source_address": "02:00:00:00:00:01", "mac_destination_address": typed},
            "arp": {"arp_operation": "Request", "arp_sender_ip": "10.0.0.1",
                    "arp_target_ip": "10.0.0.2"}}
    frame = Ether(on_wire(L3="ARP", L4="None", protocol_data=data)[0])
    assert (frame.dst, frame[ARP].pdst) == (sent, "10.0.0.2")


def test_half_the_load_when_nobody_knows_the_speed():
    """1 Gbit/s is assumed, and 1 % of it was sent as 1 / 10000. With longer
    frames it was too much then."""
    for size, pps in ((64, 744_047), (1500, 41_118)):
        interval, batch = gen.calculate_interval("Load (%)", {
            "stream_load_percentage": "50", "interface": "none0", "frame_size": size})
        assert batch / interval == pytest.approx(pps)


# ---- Start ----

def start(api, **more):     # noqa: F811
    code, said = api.start(**{"flow_tracking_enabled": False, "dpdk_enable": False, **more})
    return code, said.get("error", "")


UDP_THAT_COUNTS = {"udp_source_port": "65000", "udp_increment_source_port": True,
                   "udp_source_port_step": "100", "udp_source_port_count": "20"}


@pytest.mark.parametrize("l4, part, values, why", [
    ("UDP", "udp", {"udp_source_port": ""}, "a number is missing"),
    ("UDP", "udp", UDP_THAT_COUNTS, "'sport' requires 0 <= number <= 65535."),
    ("UDP", "ipv4", {"ipv4_ttl": "x"}, "'x' is no number"),
    ("TCP", "tcp", {"tcp_acknowledgement_number": ""}, "a number is missing"),
    ("UDP", "payload", {"payload_data": "XY"}, "'XY' isn't hex"),
], ids=["empty port", "port over 65535", "ttl", "tcp", "payload"])
def test_start_says_why_nothing_can_be_sent(api, l4, part, values, why):    # noqa: F811
    """It said that the stream runs. The reason was in the log of the server."""
    data = {**FOR_DPDK["protocol_data"]}
    data[part] = {**data.get(part, {}), **values}
    code, error = start(api, L4=l4, Payload="Pattern", protocol_data=data)
    assert code == 409 and "The packets can't be built" in error and why in error
    assert not gen.stream_tracker.active_keys()


def test_what_is_left_in_other_protocols_does_not_matter(on_wire):      # noqa: F811
    data = {**STREAM["protocol_data"], "tcp": {"tcp_source_port": "", "tcp_sequence_number": ""}}
    assert len(on_wire(protocol_data=data)) == 200
    gen.check_packets({**STREAM, "L4": "UDP", "protocol_data": data})


@pytest.mark.parametrize("more", [
    {}, TCP, IPV6, {"L4": "ICMP"}, {"L4": "IGMP"}, {"L4": "RoCEv2"}, {"L4": "UEC"},
    {"L4": "None"}, {"L3": "None", "L4": "None"}, {"L3": "ARP", "L4": "None"}, {"L2": "MPLS"},
    {"L4": "RoCEv2", "use_ibperf": True}, {"protocol_data": {}}], ids=str)
def test_a_good_stream_is_not_refused_and_not_changed(more):
    stream = {**STREAM, **more}
    before = repr(stream)
    assert server._why_not_built(stream, "ngt0") is None
    assert repr(stream) == before


# ---- DPDK that can't run on this server ----

def test_scapy_sends_when_there_is_no_tx_worker(lab, on_wire, monkeypatch):    # noqa: F811
    """The stream ended at once, although the window says that Scapy sends."""
    lab.card("ngt0", "0000:01:00.0")
    monkeypatch.setattr(gen, "_DPDK_AVAILABLE", True)
    monkeypatch.setattr(server.psutil, "net_if_stats", lambda: {"ngt0": None})
    monkeypatch.setattr(gen._dpdk_backend, "_resolve_tx_worker_bin", lambda: "/none/tx_worker")
    said = server._sending_engine(dict(FOR_DPDK), "ngt0")
    assert said["actual_engine"] == "scapy" and "is not on this server" in said["fallback_reason"]
    assert len(on_wire(**{**FOR_DPDK, "stream_id": ONE})) == 200


def test_scapy_sends_when_a_library_is_missing(lab, monkeypatch):   # noqa: F811
    lab.card("ngt0", "0000:01:00.0")
    lab.program()
    monkeypatch.setattr(server.psutil, "net_if_stats", lambda: {"ngt0": None})
    assert server._sending_engine(dict(FOR_DPDK), "ngt0")["actual_engine"] == "dpdk"
    monkeypatch.setattr(gen.subprocess, "run", lambda *a, **kw: types.SimpleNamespace(
        returncode=0, stderr="", stdout="\tlibc.so.6 => /lib/libc.so.6 (0x1)\n"
                                        "\tlibrte_ethdev.so.24 => not found\n"))
    said = server._sending_engine(dict(FOR_DPDK), "ngt0")
    assert said["actual_engine"] == "scapy"
    assert "finds no librte_ethdev.so.24" in said["fallback_reason"]


def test_not_when_dpdk_has_the_card(lab, monkeypatch):      # noqa: F811
    """Linux can't send there."""
    lab.card("ngt0", "0000:01:00.0", "vfio-pci", "0x8086")
    lab.noted(history={"0000:01:00.0": {"name": "ngt0"}})
    monkeypatch.setattr(gen._dpdk_backend, "_resolve_tx_worker_bin", lambda: "")
    with pytest.raises(ValueError, match="not on this server.*Give it back to Linux"):
        server._sending_engine(dict(FOR_DPDK), "ngt0")


@pytest.mark.parametrize("driver, sends", [("mlx5_core", 200), ("vfio-pci", 0)])
def test_a_tx_worker_that_could_not_begin(
        lab, on_wire, monkeypatch, driver, sends):      # noqa: F811
    lab.card("ngt0", "0000:01:00.0", driver)
    lab.noted(history={"0000:01:00.0": {"name": "ngt0"}})
    lab.program("tx_worker: error while loading shared libraries: librte_eal.so.24", rc=127)
    monkeypatch.setattr(gen, "_DPDK_AVAILABLE", True)
    told = {}
    for name in ("mark_runtime_engine", "set_stream_field"):
        monkeypatch.setattr(gen.stream_tracker, name, lambda *a, **kw: told.update(
            {a[2]: a[3]} if len(a) > 2 else kw))
    frames = on_wire(**{**FOR_DPDK, "stream_id": ONE})
    assert len(frames) == sends and len(lab.calls()) == 1
    if sends:
        assert told["runtime_engine"] == "scapy" and told["last_error"] is None
    else:
        assert "Give the card back" in told["last_error"]


@pytest.mark.parametrize("rate, cores, shown", [
    ("Line Rate", {}, 16), ("Line Rate", {"dpdk_tx_cores": 1}, 1),
    ("Packets Per Second (PPS)", {}, 1), ("Packets Per Second (PPS)", {"dpdk_tx_cores": 4}, 4)])
def test_the_statistics_say_how_many_cores_send(api, rate, cores, shown):   # noqa: F811
    """They said 1 for a stream that left the number to the server."""
    api.lab.card("ngt0", "0000:01:00.0")
    code, said = api.start(flow_tracking_enabled=False, stream_rate_type=rate, frame_size=64, **cores)
    assert code == 200, said
    assert api.row()["dpdk_tx_cores"] == shown and api.row()["one_flow"] is True
    api.stop()
