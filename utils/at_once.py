"""What a running stream has lost, when a DPDK receiver counts it.

Its packets are not numbered, and the sender and the receiver each say their
count once a second, at different moments. At 400 Gbit/s that difference is
millions of packets, so "at most 14%" stood at a stream that lost nothing. With
the times of the counts it is known how many were sent when the receiver
counted.
"""
from typing import List, Optional, Sequence, Tuple

KEEP = 6            # counts of the sender: the receiver's can be some seconds old
STAYS = 4.0         # seconds without a new comparison, see or_the_last()
READ = 0.02         # seconds: a worker's line is read a little later
DRIFT = 1e-4        # of the time: two clocks do not go exactly alike

Counts = Sequence[Tuple[float, int]]        # (when, how many)


def compare(sent: Counts, came: Counts, unsure: float = 0.0) -> Optional[List[int]]:
    """[packets sent when the receiver counted last, how many of them had come,
    by so many that can be wrong]. None: not known. ``unsure``: seconds between
    the two clocks."""
    for at, count in sorted(came or (), reverse=True):
        before = None
        for (began, first), (ended, last) in zip(sent or (), (sent or ())[1:]):
            rate = (last - first) / (ended - began) if ended > began else 0
            if rate > 0 and began <= at <= ended:
                changes = abs(rate - before) if before is not None else 0
                return [int(first + rate * (at - began)), int(count),
                        int(rate * (unsure + READ) + changes * (ended - began) / 4) + 1]
            before = rate
    return None


def or_the_last(known: Optional[List[int]], before: Optional[Tuple[float, List[int]]],
                sent: Counts, now: float) -> Tuple[float, Optional[List[int]]]:
    """(when, what compare() has said last). ``before``: what this returned at
    the last look. The sender is ready first, and then there is no count of it
    that is late enough. Not when the receiver has stopped to count."""
    if known:
        return now, known
    if before and sent and before[0] >= sent[-1][0] - STAYS:
        return before
    return 0.0, None


class OtherClock:
    """The clock of another server, as well as its answers tell it."""

    def __init__(self):
        self.ahead = self.unsure = self.since = None

    def read(self, asked: float, now_there: float, answered: float) -> None:
        """``asked`` and ``answered`` by our clock. The quickest answer tells it best."""
        ahead, unsure = now_there - (asked + answered) / 2, max(0.0, answered - asked) / 2
        if self.since is not None:
            was = self.unsure + DRIFT * abs(asked - self.since)
            if unsure > was and abs(ahead - self.ahead) <= unsure + was:
                return
        self.ahead, self.unsure, self.since = ahead, unsure, asked

    def ours(self, counts: Counts) -> List[Tuple[float, int]]:
        return [(at - self.ahead, count) for at, count in counts]
