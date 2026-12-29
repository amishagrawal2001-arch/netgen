"""What the DPDK sender (tx_worker.c) puts on the wire. The real program runs
with the stand-in for DPDK and the card in dpdk_standin/."""
import re
import signal
import sys
import time
from collections import Counter
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dpdk_workers  # noqa: E402
from dpdk_workers import checksums, send  # noqa: E402

pytestmark = pytest.mark.skipif(not dpdk_workers.COMPILER, reason="no C compiler here")
CARDS = ("mlx5", "bnxt", "intel", "plain")


def lengths(run):
    return {len(frame) for _, frame in run.frames}


def most_within(run, seconds):
    """The largest number of frames in any such time."""
    times = [t for t, _ in run.frames]
    first = most = 0
    for last, t in enumerate(times):
        while t - times[first] > seconds:
            first += 1
        most = max(most, last - first + 1)
    return most


def signature(frame):
    """(queue, number) that the sender writes into a frame"""
    m = re.search(rb"\[one/q(\d+)#(\d+)\]", frame)
    return int(m[1]), int(m[2])


# ── the rate ────────────────────────────────────────────────────────


def test_a_rate_below_the_number_of_cores_is_not_a_flood():
    """A core whose share was 0 sent without a limit: millions of frames."""
    runs = {(pps, cores): send(pps=pps, cores=cores, duration=2)
            for pps, cores in ((1, 2), (7, 8))}
    assert {key: run.end().final for key, run in runs.items()} == {
        (1, 2): (2, 0), (7, 8): (14, 0)}


def test_low_rates_are_right_and_come_one_by_one():
    """They came in groups of 64, at least one a second for each core."""
    runs = {(pps, cores): send(dict(stop_after=2), pps=pps, cores=cores)
            for pps in (10, 100) for cores in (1, 8)}
    for (pps, cores), run in runs.items():
        assert run.end().final[0] == pytest.approx(pps * 2, abs=1), (pps, cores)
        assert most_within(run, 0.5 / pps) <= 2, (pps, cores)


def test_a_duration_with_a_rate_is_an_exact_number():
    runs = {cores: send(pps=1000, cores=cores, duration=2) for cores in (1, 3)}
    assert {cores: run.end().final for cores, run in runs.items()} == {1: (2000, 0), 3: (2000, 0)}
    assert all(run.seconds >= 2 for run in runs.values())


def test_a_slow_stream_lasts_as_long_as_asked():
    """Its last packet is out a second before."""
    run = send(pps=1, duration=2).end()
    assert (run.rc, run.final) == (0, (2, 0)) and run.seconds >= 2


def test_a_pause_is_not_made_up_for_at_line_rate():
    run = send(dict(pause_at=0.5, stop_after=2), pps=10000).end()
    gaps = [b - a for (a, _), (b, _) in zip(run.frames, run.frames[1:])]
    assert max(gaps) >= 1                       # the pause was there
    assert most_within(run, 0.01) <= 200        # 100 are asked for


@pytest.mark.parametrize("cores", (1, 4))
def test_a_short_pause_is_made_up_for_little_by_little(cores):
    """Linux held all cores for a moment, and what they had missed went out at
    once: more than a card can take when the packets are small."""
    run = send(dict(pause_at=0.5, pause=0.004), pps=100_000 * cores, cores=cores, duration=1).end()
    assert run.final == (100_000 * cores, 0)            # nothing is left out
    gaps = [b - a for (a, _), (b, _) in zip(run.frames, run.frames[1:])]
    assert max(gaps) >= 0.0035                          # the pause was there
    assert most_within(run, 0.003) <= (300 * 4 / 3 + 2 * 64) * cores


def test_line_rate_gives_every_flow_its_share():
    """What the card had no room for was thrown away: always the end of a group
    of 64 packets, so always the same of the 256 flows."""
    runs = {n: send(dict(gbps=0.1, frees=n), pps=0, duration=1, dst_port_count=256)
            for n in (1, 32)}
    for n, run in runs.items():
        assert run.end().final[1] == 0
        shares = Counter(frame[36:38] for _, frame in run.frames)
        assert len(shares) == 256
        assert max(shares.values()) - min(shares.values()) <= 1, n
        assert [signature(frame)[1] for _, frame in run.frames] == list(range(len(run.frames)))


# ── the frames ──────────────────────────────────────────────────────


@pytest.mark.parametrize("card", CARDS)
def test_the_checksums_are_right(card):
    """The UDP one was wrong with every card that doesn't do all of it."""
    runs = [send(dict(card=card, stop_after=0.5), pps=1000, size=size, **more)
            for size in (60, 65, 128, 1500)
            for more in ({}, dict(src_ip_count=7, dst_port_count=5),
                         dict(vlan=5, enable_timestamps=True))]
    for run in runs:
        assert len(run.end().frames) > 400
        assert {checksums(frame) for _, frame in run.frames} == {(True, True)}, run.process.args


def test_no_udp_checksum_when_it_is_not_wanted():
    runs = [send(dict(card=card), duration=1, pps=100, no_udp_csum=True) for card in CARDS]
    for run in runs:
        assert {checksums(frame) for _, frame in run.end().frames} == {(True, None)}


@pytest.mark.parametrize("card", CARDS)
def test_long_frames_are_sent(card):
    """Above 2048 bytes nothing was sent, and nothing said why."""
    runs = {(size, old): send(dict(card=card, old_mlx5=old), pps=500, duration=1, size=size)
            for size in (1519, 2048, 2049, 9000, 9216) for old in (0, 1)}
    for (size, old), run in runs.items():
        assert run.end().final == (500, 0), size
        assert len(run.frames) == 500 and lengths(run) == {size}
        assert {checksums(frame) for _, frame in run.frames} == {(True, True)}
        assert run.log[-1] == "cleanup linux_mtu=1500"      # as before


def test_the_mtu_of_linux_stays_when_it_is_large_enough():
    """Newer versions of the mlx5 driver give Linux the MTU of DPDK."""
    runs = {(mtu, size): send(dict(linux_mtu=mtu), pps=100, duration=1, size=size)
            for mtu, size in ((1400, 64), (1400, 1418), (1500, 1518), (9000, 64), (9000, 9018))}
    for (mtu, size), run in runs.items():
        assert run.end().final == (100, 0) and len(run.frames) == 100
        assert run.log[1:3] == [f"configure rxq=0 txq=1 mq=0 rss=0 mtu={mtu}", "start"]
        assert run.log[-1] == f"cleanup linux_mtu={mtu}"


def test_another_program_that_puts_the_mtu_back():
    """Two streams with long frames on one port, and the first ends."""
    run = send(dict(mtu_lost=0.5), pps=500, duration=3, size=9000).end()
    assert run.final == (1500, 0)
    assert len(run.frames) >= 900 and run.frames[-1][0] > 2.9
    assert run.log[-1] == "cleanup linux_mtu=1500"


def test_a_card_that_refuses_long_frames_says_so():
    for card in (dict(max_mtu=1500), dict(keeps_mtu=1), dict(keeps_mtu=1, old_mlx5=1),
                 dict(card="intel", keeps_mtu=1)):
        run = send(card, size=9000).end()
        assert run.rc == 1 and "cannot send frames of 9000 bytes" in run.err, run.err
        assert run.log[-1] == "cleanup linux_mtu=1500"
        assert send(card, size=1514, pps=100, duration=1).end().final == (100, 0)


def test_too_little_memory_is_an_error_with_the_amount():
    run = send(dict(memory_mb=20), size=9000).end()
    assert run.rc == 1 and "mbuf_pool: cannot get 69 MB of huge pages" in run.err


# ── the port ────────────────────────────────────────────────────────


def test_a_sender_leaves_the_incoming_packets_to_linux():
    """It took all of them with a receive queue that it never read."""
    shared = send(pps=100, duration=1)
    needs_one = send(dict(needs_rxq=1), pps=100, duration=1)
    others = [send(dict(card=card), pps=100, duration=1) for card in CARDS[1:]]
    log = shared.end().log
    assert any(line.startswith("configure rxq=0 ") for line in log)
    log += needs_one.end().log
    assert log.index("isolate 1") < log.index("start", log.index("isolate 1"))
    for run in others:
        log += run.end().log
    for run in (shared, needs_one, *others):
        assert run.final == (100, 0)
    assert "promiscuous" not in log


def test_the_first_packet_waits_for_the_link():
    """A card gets its link only some time after the start. The packets of that
    time were lost, and it counted for the duration."""
    run = send(dict(link_after=1.5), pps=1000, duration=1).end()
    assert run.final == (1000, 0) and run.frames[0][0] >= 1.5
    stats = [line for line in run.out.splitlines() if line.startswith("STAT ")]
    assert stats[0].startswith("STAT stream=one tx=0 drop=0 frame=64 pps_target=1000 burst=")
    assert stats[0].endswith(" link=down")
    assert "link=down" not in stats[-1] and "link=down" not in run.out.splitlines()[-1]


def test_a_port_without_a_link_says_so_and_ends_on_stop():
    runs = [send(dict(link_after=100, stop_after=6.5), pps=pps) for pps in (0, 10000)]
    for run in runs:
        assert run.end().rc == 0 and run.seconds < 8        # after 3 seconds it is killed
        lines = [line for line in run.out.splitlines() if line.startswith("STAT")]
        assert len(lines) >= 6 and all(line.endswith(" link=down") for line in lines)


@pytest.mark.parametrize("sig", (signal.SIGINT, signal.SIGTERM))
def test_a_stop_cleans_up_and_gives_the_last_count(sig):
    run = send(dict(stop_after=0.7, signal=int(sig)), pps=1000).end()
    assert run.rc == 0 and run.final == (len(run.frames), 0)
    assert run.log[-3:] == ["stop lost_in_ring=0", "close", "cleanup linux_mtu=1500"]


# ── the options ─────────────────────────────────────────────────────


@pytest.mark.parametrize("option, value, limits", (
    ("dst_port", "70000", "0 to 65535"), ("src_port", "-1", "0 to 65535"),
    ("pps", "abc", "0 to "), ("pps", "-1", "0 to "), ("pps", "0.5", "0 to "), ("pps", "", "0 to "),
    ("vlan", "5000", "0 to 4094"), ("vlan", "abc", "0 to 4094"), ("size", "abc", "0 to 16000"),
    ("duration", "10s", "0 to "), ("tx_cores", "two", "0 to "),
    ("src_ip_count", "99999999999", "0 to 4294967295")))
def test_a_bad_number_ends_with_the_name_of_the_option(option, value, limits):
    run = send(**{option: value}).end()
    name = option.replace("_", "-")
    assert run.rc == 1 and f"invalid --{name}: must be {limits}" in run.err, run.err
    assert run.err.endswith(f", got {value}\n") and not run.frames


def test_what_the_server_passes_is_still_taken():
    """The nearest good value is used for these, they are not refused."""
    run = send(size=10, burst=5000, pps=1000, duration=1, src_ip_count=0, vlan=0, cores=2).end()
    assert run.final == (1000, 0) and lengths(run) == {60}


@pytest.mark.parametrize("option, value", (
    ("src_ip", "999.1.1.1"), ("dst_ip", ""), ("src_mac", "zz:00:00:00:00:02"), ("dst_mac", "2")))
def test_a_bad_address_ends_with_the_name_of_the_option(option, value):
    """It printed how to call the program, and the user saw "exit code 1"."""
    run = send(**{option: value}).end()
    assert run.rc == 1 and not run.frames
    assert run.err.endswith(f"invalid --{option.replace('_', '-')}: {value}\n")


def test_it_says_how_many_packets_were_due():
    """A card that takes none any more was only seen from a count that rose by
    one a second."""
    runs = {name: send(dict(stop_after=4.5, **card), pps=pps) for name, card, pps in (
        ("full", dict(full_after=1.5), 1000), ("free", {}, 1000), ("flood", dict(gbps=1), 0))}
    lines = {name: [(int(m[1]), int(m[2])) for m in re.finditer(
        r"^STAT stream=\S+ tx=(\d+) .* due=(\d+)$", run.end().out, re.M)] for name, run in runs.items()}
    assert [due for _, due in lines["full"]] == pytest.approx([1000, 2000, 3000, 4000], rel=0.02)
    assert len({sent for sent, _ in lines["full"][1:]}) == 1
    assert all(sent == pytest.approx(due, rel=0.02) for sent, due in lines["free"])
    assert {due for _, due in lines["flood"]} == {0}


def test_a_line_has_the_count_of_its_own_moment():
    """The card answered the question for its link late, because another program
    started on it, and the count was from before that. The chart showed 357
    Gbit/s after a start, 291 were sent."""
    run = send(dict(link_slow=0.8, clock=None), pps=1000)
    lines = [(int(m[1]), time.monotonic()) for m in (
        re.match(r"STAT stream=\S+ tx=(\d+)", run.process.stdout.readline()) for _ in range(4)) if m]
    run.stop()
    assert len(lines) == 4
    for (before, began), (sent, now) in zip(lines, lines[1:]):
        assert (sent - before) / (now - began) == pytest.approx(1000, rel=0.15)


def test_no_more_is_due_than_the_duration_allows():
    run = send(pps=100, duration=2).end()
    assert run.final == (200, 0)
    assert max(int(due) for due in re.findall(r" due=(\d+)", run.out)) <= 200
