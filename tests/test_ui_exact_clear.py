"""Clear Stats while packets do not come: only what was sent and lost after
the click counts after it, also when it was clicked twice, or before two looks
have shown that nothing comes."""
import json

import pytest

pytest.importorskip("PyQt5")
from tests.test_ui_exact_loss import RATE, claims, looks, never   # noqa: E402
from tests.test_ui_stats_loss import ROWS  # noqa: E402
from tests.ui_streams import run  # noqa: E402


def outage(first, last):
    return lambda n: first * RATE <= n < last * RATE


def two_percent(n):
    return n % 50 == 7


def behind(name):
    """So many seconds the receiver is late."""
    return 5 if name.startswith("late") else 0.3


# {name: (which packets are lost, the looks)}
STREAMS = {name: (lost, looks(40, lost, **more)) for name, lost, more in (
    ("twice", outage(10, 20), dict(clear=(15, 15))),
    ("again a look later", outage(10, 20), dict(clear=(15, 16))),
    ("again after 3 looks", outage(10, 20), dict(clear=(13, 16, 16))),
    ("twice, ends before the stream", outage(10, 40), dict(clear=(15, 15))),
    ("first half second", outage(11.5, 20), dict(clear=(12,))),
    ("first second", outage(10.9, 20), dict(clear=(12,))),
    ("second second", outage(10.9, 20), dict(clear=(13,))),
    ("just over", outage(10.9, 13.5), dict(clear=(13,))),
    ("from the start", outage(0, 12), dict(clear=(8, 8))),
    ("at the start", outage(0, 12), dict(clear=(2,))),
    ("late receiver", never, dict(clear=(20, 20), behind=5)),
    ("late receiver, 2 %", two_percent, dict(clear=(20, 20), behind=5)),
    # Like a DPDK sender: at the first look it has not said yet that it could
    # send them all.
    ("not known at the click", two_percent, dict(clear=(4,), known=lambda t: t > 4)),
)}


@pytest.fixture(scope="module")
def table():
    """{stream: (sent at the last click, [(second, sent, received, Loss %)])}"""
    rows = {name: rows for name, (_lost, rows) in STREAMS.items()}
    return run(ROWS + f"""
for name, rows in json.loads({json.dumps(json.dumps(rows))}).items():
    seen, tx = [], 0
    for row in rows:
        if row == "clear":
            w.clear_cached_statistics()
            seen, clicked = [], tx
            continue
        t, tx = row.pop("asked"), row["tx"]
        loss(row.pop("tx"), row.pop("rx"), stream_id=name, _asked_at=t, **row)
        seen.append([t] + shown())
    say(**{{name: [clicked, seen]}})
""")


@pytest.mark.parametrize("name", STREAMS)
def test_only_what_comes_after_the_click_counts(table, name):
    lost, _rows = STREAMS[name]
    clicked, seen = table[name]
    sent = 40 * RATE - clicked
    real = sum(map(lost, range(clicked, 40 * RATE)))
    # Those on their way at the click count before or after it. The first look
    # that says what is missing can be a second later.
    near = 0.02 * (behind(name) + 1) * RATE if lost is two_percent else 0
    _t, tx, rx, says = seen[-1]
    assert int(tx.replace(",", "")) == sent
    assert int(rx.replace(",", "")) == pytest.approx(sent - real, abs=near)
    assert float(says.rstrip("%")) == pytest.approx(
        100 * real / sent, abs=0.006 + 100 * near / sent)


@pytest.mark.parametrize("name", STREAMS)
def test_each_look_after_the_click(table, name):
    lost, _rows = STREAMS[name]
    clicked, seen = table[name]
    for t, says in claims(seen[:-1]).items():
        if says == 100:
            assert lost(int((t - 0.4) * RATE)) or lost(int((t - 3) * RATE)), t
            continue
        came = round((t - behind(name)) * RATE)     # the last one, or nearly
        if came - clicked < RATE:
            continue
        real = 100 * sum(map(lost, range(clicked, came))) / (came - clicked)
        assert says == pytest.approx(real, abs=1.5 if lost is two_percent else 0.2), t
    if lost is never:
        assert not [says for says in claims(seen).values() if says]
