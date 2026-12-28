"""What a stream has lost while it runs, when a DPDK receiver counts it."""
import random

import pytest

from utils.at_once import KEEP, OtherClock, compare, or_the_last


def run(seconds, lost=lambda t: 0.0, pps=32.5e6, ahead=0.0, trip=0.01, seed=1):
    """A look every 2 s: (second, what the server says, % lost up to then).
    The clock of the receiver is ``ahead``, an answer needs up to ``trip``."""
    chance, step = random.Random(seed), 0.01
    came = [0.0]
    for n in range(int(seconds / step) + 200):
        came.append(came[-1] + pps * step * (1 - lost(n * step)))
    clock, tx, rx, out = OtherClock(), chance.random(), chance.random(), []
    for t in range(3, seconds, 2):
        there, back = chance.uniform(0, trip), chance.uniform(0, trip)
        clock.read(t, t + there + ahead, t + there + back)
        # A line is read up to 10 ms after it was written.
        sent = [(n + tx + chance.uniform(0, .01), int(pps * (n + tx)))
                for n in range(int(t - tx) + 1)][-KEEP:]
        last = int(t + there - rx) + rx
        counts = [(at + ahead, int(came[int(at / step)])) for at in (last - 1, last) if at > 0]
        real = 100 * (1 - came[int(last / step)] / (pps * last)) if last > 0 else 0
        out.append((t, compare(sent, clock.ours(counts), clock.unsure), real))
    return out


@pytest.mark.parametrize("ahead", [0, 3600, -250.5])
@pytest.mark.parametrize("percent", [0, 0.5, 20])
def test_the_counts_of_one_moment(ahead, percent):
    for seed in range(20):
        for t, (sent, came, unsure), real in run(60, lambda t: percent / 100, ahead=ahead, seed=seed):
            assert abs((sent - came) * 100 / sent - real) <= unsure * 100 / sent + 0.02
            assert unsure * 100 / sent < 6 / t, "at 20 s: 0.3%, and not 14%"


def test_what_was_lost_at_the_start_stays():
    """The rates of now would say 0%."""
    last = run(40, lambda t: t < 2)[-1]
    sent, came, unsure = last[1]
    assert 4 < (sent - came - unsure) * 100 / sent < 5.6


def test_not_known():
    steady = [(n, n * 1000) for n in range(5)]
    assert compare(steady, [(2.5, 2500)]) == [2500, 2500, 21]
    assert compare(steady, [(2.5, 2500), (4.5, 4500)])[0] == 2500, "4.5 is later than all of the sender"
    for sent, came in ((steady, []), ([], [(2, 1)]), (None, None), (steady[:1], [(0, 1)]),
                       (steady, [(9, 9000)]), ([(1, 5), (2, 5)], [(1.5, 5)])):
        assert compare(sent, came) is None


def test_a_clock_that_was_set_is_noticed():
    clock = OtherClock()
    clock.read(100, 110.001, 100.002)
    clock.read(200, 210.3, 200.6)
    assert clock.ahead == pytest.approx(10) and clock.unsure == pytest.approx(.001), "a slow answer"
    clock.read(300, 350.01, 300.02)
    assert clock.ours([(350, 7)]) == [(pytest.approx(300), 7)]


def test_the_end_of_the_sender_does_not_make_it_unknown():
    """The table showed "≤ 19.63%" for a second, at a stream that lost 0.01%."""
    sent = [(n, n * 1000) for n in range(20, 26)]
    at = or_the_last([24000, 24000, 21], None, sent, 25.2)
    assert at == (25.2, [24000, 24000, 21])
    assert or_the_last(None, at, sent, 28.0) == at, "it has sent all, the receiver still counts"
    newer = or_the_last([25000, 24990, 21], at, sent, 25.9)
    assert newer == (25.9, [25000, 24990, 21])
    # The sender goes on, and the receiver has not counted for some seconds.
    assert or_the_last(None, at, [*sent, (30, 30000)], 30.1)[1] is None
    assert or_the_last(None, None, sent, 25)[1] is None and or_the_last(None, None, None, 25)[1] is None
