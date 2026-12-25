"""v0.5.428 (streams bug 6) — Seconds-mode Scapy streams must send
round(pps * duration) packets, not one extra batch.

calculate_interval at 100 pps gives batch=25 / interval=0.25 s. The
Generic and UEC loops slept to next_batch_time and sent with no
deadline check, checking the duration only AFTER the send, so a 30 s
run sent 121 batches = 3025 (always exactly one extra batch). When the
duration isn't a multiple of the interval (e.g. 40 pps -> 0.625 s) all
four loops (Generic / UEC / RoCEv2 / ARP) overshoot, because every
batch that STARTS before the deadline is sent whole.

These tests drive the real ``generate_packets`` with a fake clock
(``multithreaded_traffic_gen.time``) and a fake ``sendp``, so the count
is exact and the run takes milliseconds.
"""
from __future__ import annotations

import subprocess
import sys
import threading
import types
import uuid
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

mtg = pytest.importorskip("multithreaded_traffic_gen")


class _FakeClock:
    """Fake ``time`` module. ``late`` makes every sleep wake that many
    seconds after it was asked to (a real kernel never wakes early and
    often wakes a little late)."""

    def __init__(self, start=1000.0, late=0.0):
        self.t = float(start)
        self.late = float(late)

    def perf_counter(self):
        return self.t

    def monotonic(self):
        return self.t

    def time(self):
        return self.t

    def sleep(self, dt):
        if dt and dt > 0:
            self.t += dt + self.late


class _FakePkt:
    def copy(self):
        return self

    def __bytes__(self):
        return b"a frame"


_PKT_CFG = {
    k: [None] for k in (
        "vlan_ids", "mac_src_list", "mac_dst_list", "ipv4_src_list",
        "ipv4_dst_list", "ipv6_src_list", "ipv6_dst_list",
        "tcp_sport_list", "tcp_dport_list", "tcp_seq_list",
        "udp_sport_list", "udp_dport_list",
    )
}


def _stream(engine, *, pps=None, seconds=None, max_packets=0,
            line_rate=False):
    sd = {
        "stream_id": str(uuid.uuid4()),
        "name": f"dur-{engine}",
        "flow_tracking_enabled": False,
        "max_packets": max_packets,
    }
    if line_rate:
        sd["tx_rate"] = {"mode": "line"}
    else:
        sd["tx_rate"] = {"mode": "pps", "pps": pps}
    if seconds is None:
        sd["tx_duration"] = {"mode": "Continuous"}
    else:
        sd["tx_duration"] = {"mode": "Seconds", "seconds": seconds}
    if engine == "generic":
        sd["L4"] = "UDP"
    elif engine == "uec":
        sd["L4"] = "UEC"
        sd["protocol_data"] = {"mac": {
            "mac_source_address": "02:00:00:00:00:01",
            "mac_destination_address": "02:00:00:00:00:02",
        }}
    elif engine == "rocev2":
        sd["L4"] = "RoCEv2"
    elif engine == "arp":
        sd["L3"] = "ARP"
    else:
        raise AssertionError(engine)
    return sd


def _run(monkeypatch, stream_data, *, send_cost=0.0, max_calls=200_000,
         late=0.0, send_times=None):
    clock = _FakeClock(late=late)
    sizes = []
    stop_event = threading.Event()

    def _fake_sendp(pkts, iface=None, verbose=False):
        sizes.append(len(pkts))
        if send_times is not None:
            send_times.append(clock.t)
        clock.t += send_cost(len(sizes)) if callable(send_cost) else send_cost
        if len(sizes) > max_calls:  # runaway guard, never hit when correct
            stop_event.set()

    monkeypatch.setattr(mtg, "time", clock)
    monkeypatch.setattr(mtg, "sendp", _fake_sendp)
    monkeypatch.setattr(mtg, "tx_line", lambda _iface: None)
    monkeypatch.setattr(mtg, "_DPDK_AVAILABLE", False)
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **kw: types.SimpleNamespace(
            returncode=0, stdout="", stderr=""),
    )
    monkeypatch.setattr(mtg, "setup_interleaved_pcap",
                        lambda **kw: (lambda: None))
    monkeypatch.setattr(mtg, "_diagnose_tx_vlan", lambda *a, **kw: None)
    monkeypatch.setattr(mtg, "get_packet_config", lambda sd: _PKT_CFG)
    monkeypatch.setattr(mtg, "build_generic_packet",
                        lambda *a, **kw: _FakePkt())
    monkeypatch.setattr(mtg, "_apply_frame_size", lambda pkt, sd: pkt)
    monkeypatch.setattr(mtg, "generate_arp_packet", lambda sd: _FakePkt())
    monkeypatch.setattr(mtg, "generate_uec_rocev2_packet",
                        lambda *a, **kw: _FakePkt())
    monkeypatch.setattr(mtg, "generate_rocev2_packet",
                        lambda sd, pkt_cfg=None, index=0: [_FakePkt()])

    iface = f"ngt-test-{stream_data['stream_id'][:6]}"
    try:
        mtg.generate_packets(stream_data, iface, stop_event)
    finally:
        mtg.stream_tracker.remove_stream_by_id(
            iface, stream_data["stream_id"])
    assert len(sizes) <= max_calls, "TX loop did not terminate"
    return sizes


ENGINES = ["generic", "uec", "rocev2", "arp"]


@pytest.mark.parametrize("engine", ENGINES)
def test_100pps_30s_sends_exactly_3000(monkeypatch, engine):
    """The srv01 observation: 30 s / 100 pps finished with tx=3025."""
    sizes = _run(monkeypatch, _stream(engine, pps=100, seconds=30))
    assert sum(sizes) == 3000, (sum(sizes), len(sizes))


@pytest.mark.parametrize("engine", ENGINES)
def test_low_rate_10pps_3s_sends_exactly_30(monkeypatch, engine):
    sizes = _run(monkeypatch, _stream(engine, pps=10, seconds=3))
    assert sum(sizes) == 30, sizes


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("pps,seconds,expected", [
    (45, 3, 135),   # batch 4 every 0.0889 s: 33.75 batches fit
    (39, 1, 39),    # batch 3 every 0.0769 s: 13 batches fit
    (259, 3, 777),  # batch 25 every 0.0965 s: 31.08 batches fit
    (7, 2, 14),     # batch 1 every 0.1429 s
])
def test_non_integer_batches_clamp_final_batch(
        monkeypatch, engine, pps, seconds, expected):
    sizes = _run(monkeypatch, _stream(engine, pps=pps, seconds=seconds))
    assert sum(sizes) == expected, sizes


def test_send_cost_does_not_reintroduce_overshoot(monkeypatch):
    """A real sendp takes time; with 2 ms per batch the generic loop
    must still stop at exactly 3000."""
    sizes = _run(monkeypatch, _stream("generic", pps=100, seconds=30),
                 send_cost=0.002)
    assert sum(sizes) == 3000


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("pps,seconds,late,expected", [
    # 100 pps, each sleep 5 ms late. Scheduling from the previous
    # batch's start drifts 5 ms per batch, so the last ones start
    # after the 30 s deadline.
    (100, 30, 0.005, 3000),
    # 1000 pps, 1 ms late per wake for 60 s.
    (1000, 60, 0.001, 60000),
    # 1000 pps, a modest 100 us wake-up delay over 10 minutes.
    (1000, 600, 0.0001, 600000),
], ids=["100pps-30s-5ms", "1000pps-60s-1ms", "1000pps-600s-100us"])
def test_late_sleep_wakeups_do_not_drop_the_last_batch(
        monkeypatch, engine, pps, seconds, late, expected):
    """Reviewer defect (v0.5.428 bug 6 follow-up): the Generic and UEC
    loops set next_batch_time = batch_start_time + interval, so every
    late wake-up pushed the whole remaining schedule back. With the
    deadline check before the send, once the accumulated lateness
    passed one interval the last batch due before the deadline started
    after it and was dropped. Seconds mode now keeps a fixed schedule
    from start_time (as RoCEv2 and ARP already did), so the count is
    exact whatever the sleep lateness."""
    sizes = _run(monkeypatch, _stream(engine, pps=pps, seconds=seconds),
                 late=late)
    assert sum(sizes) == expected, (sum(sizes), len(sizes))


@pytest.mark.parametrize("engine", ["generic", "uec"])
def test_continuous_mode_keeps_relative_spacing_after_a_stall(
        monkeypatch, engine):
    """After one slow send the next batch is spaced a full interval after
    the slow batch started (no catch-up burst). Only duration-bounded
    pps runs use the fixed schedule."""
    send_times = []

    def _cost(n):
        return 1.0 if n == 3 else 0.0  # third batch stalls for 1 s

    sizes = _run(monkeypatch,
                 _stream(engine, pps=100, seconds=None, max_packets=250),
                 send_cost=_cost, send_times=send_times)
    assert sum(sizes) == 250
    gaps = [b - a for a, b in zip(send_times, send_times[1:])]
    # interval is 0.1 s; the stalled batch's gap is 1.0 s, every other
    # gap is one interval -- none is shorter (no burst to catch up).
    assert min(gaps) == pytest.approx(0.1), gaps


@pytest.mark.parametrize("engine", ["generic", "uec"])
@pytest.mark.parametrize("pps", [5, 100, 400, 1000, 5000])
def test_continuous_mode_makes_up_for_late_wakeups(monkeypatch, engine, pps):
    """With several streams each thread wakes up late, every time. Five of
    400 pps reached 366."""
    send_times = []
    _run(monkeypatch, _stream(engine, pps=pps, seconds=None, max_packets=pps * 20),
         late=0.008, send_times=send_times)
    assert send_times[-1] - send_times[0] == pytest.approx(20, abs=0.25)


@pytest.mark.parametrize("pps", [3, 10, 25, 100, 330, 1000, 9999, 100_000])
def test_each_second_has_the_same_number_of_packets(pps):
    """The statistics look once a second. With batches of 25 it saw 75 packets
    in one second and 125 in the next."""
    interval, batch = mtg.calculate_interval("Packets Per Second (PPS)", {"stream_pps_rate": pps})
    assert batch / interval == pytest.approx(pps)
    assert batch <= max(1, pps / 10)


# ─── unchanged semantics ───


@pytest.mark.parametrize("engine", ENGINES)
def test_continuous_max_packets_still_clamped(monkeypatch, engine):
    """T2 clamp behaviour is untouched: continuous + max_packets=60."""
    sizes = _run(monkeypatch,
                 _stream(engine, pps=100, seconds=None, max_packets=60))
    assert sum(sizes) == 60, sizes


def test_seconds_with_smaller_max_packets_stops_at_max(monkeypatch):
    sizes = _run(monkeypatch,
                 _stream("generic", pps=100, seconds=30, max_packets=1010))
    assert sum(sizes) == 1010


def test_line_rate_seconds_mode_is_not_pps_clamped(monkeypatch):
    """Line Rate has no pps target; batches stay full-size and the run is
    bounded by the deadline only."""
    sizes = _run(monkeypatch, _stream("generic", line_rate=True, seconds=1),
                 send_cost=0.01)
    assert sizes, "line-rate stream sent nothing"
    assert len(set(sizes)) == 1 and sizes[0] == 256, set(sizes)
    # ~1 s / 10 ms per batch
    assert 99 <= len(sizes) <= 101, len(sizes)
