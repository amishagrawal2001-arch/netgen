"""The server starts the real DPDK programs, compiled with dpdk_standin/, and
reads what they print."""
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dpdk_workers  # noqa: E402
import multithreaded_traffic_gen as gen  # noqa: E402
from utils import dpdk_rx_worker, dpdk_tx_worker, systemd_scope  # noqa: E402

pytestmark = pytest.mark.skipif(not dpdk_workers.COMPILER, reason="no C compiler here")
STREAM = {
    "stream_id": "real-one", "name": "d", "L3": "IPv4", "L4": "UDP",
    "stream_rate_type": "Packets Per Second (PPS)", "stream_pps_rate": 1000,
    "tx_duration": {"mode": "seconds", "seconds": 1}, "dpdk_corelist": "0,1", "frame_size": 9000,
    "protocol_data": {
        "mac": {"mac_source_address": "02:00:00:00:00:01",
                "mac_destination_address": "02:00:00:00:00:02"},
        "ipv4": {"ipv4_source": "10.0.0.1", "ipv4_destination": "10.0.0.2"},
        "udp": {"udp_source_port": "1", "udp_destination_port": "4791"}}}


@pytest.fixture
def card(tmp_path, monkeypatch):
    """The files of the card: what was sent, and what will come in."""
    programs = {name: dpdk_workers.program(name) for name in ("tx_worker", "rx_worker")}
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: types.SimpleNamespace(
        returncode=1, stdout="", stderr=""))
    monkeypatch.setattr(systemd_scope, "build_systemd_run_prefix", lambda **kw: [])
    monkeypatch.setattr(systemd_scope, "has_systemd_run", lambda *a: False)
    monkeypatch.setattr(gen, "stream_tracker", gen.StreamTracker())
    monkeypatch.setattr(dpdk_tx_worker, "_resolve_tx_worker_bin", lambda *a: programs["tx_worker"])
    monkeypatch.setattr(dpdk_rx_worker, "_resolve_rx_worker_bin", lambda *a: programs["rx_worker"])
    monkeypatch.setattr(dpdk_tx_worker, "_iface_to_bdf", lambda port: "0000:01:00.0")
    # This computer can have another card there.
    monkeypatch.setattr(dpdk_tx_worker, "_pci_vendor", lambda bdf: "")
    monkeypatch.setenv("ASAN_OPTIONS", "detect_leaks=0")
    monkeypatch.setenv("CARD_TX", str(tmp_path / "tx.pcap"))
    monkeypatch.setenv("CARD_RX", str(tmp_path / "rx.pcap"))
    return tmp_path


def _send(until_stopped=False):
    stop, kept = threading.Event(), []
    gen.stream_tracker.on_ended = lambda row: kept.append(row["tx_count"])
    gen.stream_tracker.add_stream({"stream_id": "real-one", "interface": "ngt0", "stop_event": stop})
    if until_stopped:
        def stops():
            until = time.monotonic() + 20
            while (not gen.stream_tracker.get_tx_count_by_id("ngt0", "real-one")
                   and time.monotonic() < until):
                time.sleep(0.02)
            stop.set()
        threading.Thread(target=stops, daemon=True).start()
    stream = {**STREAM, "tx_duration": {}} if until_stopped else dict(STREAM)
    rc = dpdk_tx_worker.run_stream(stream, "ngt0", stop, gen.stream_tracker,
                                   tx_worker_bin=dpdk_tx_worker._resolve_tx_worker_bin())
    gen.on_stream_stopped("ngt0", "real-one")
    return rc, kept


def test_the_sent_packets_are_counted(card, monkeypatch):
    monkeypatch.setenv("CARD_CLOCK", "own")
    assert _send() == (0, [1000])
    assert len(dpdk_workers.read_pcap(card / "tx.pcap")) == 1000


def test_the_count_after_stop_is_that_of_the_card(card):
    rc, kept = _send(until_stopped=True)
    assert rc == 0 and kept == [len(dpdk_workers.read_pcap(card / "tx.pcap"))]


def test_the_received_packets_are_counted(card):
    dpdk_workers.write_pcap(card / "rx.pcap", [dpdk_workers.udp_frame(9000)] * 50)
    receiver = dpdk_rx_worker.start_rx_worker(
        stream_id="real-one", pci_bdf="0000:01:00.0", lcores="0,1", dst_port=4791)
    until = time.monotonic() + 10
    while not receiver.latest() and time.monotonic() < until:
        time.sleep(0.05)
    assert dpdk_rx_worker.stop_rx_worker(receiver)["matched_pkts"] == 50
