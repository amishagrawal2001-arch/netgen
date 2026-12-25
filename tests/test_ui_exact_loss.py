"""Loss % when the server says how many of the numbered packets are missing:
it is exact while the stream runs, whatever the age of the two counts."""
import json
from bisect import bisect_left

import pytest

pytest.importorskip("PyQt5")
from tests.test_ui_stats_loss import ROWS  # noqa: E402
from tests.ui_streams import run  # noqa: E402

RATE = 1000


def never(_n):
    return False


def looks(seconds, lost=never, behind=0.3, known=lambda t: True, run="1", clear=(),
          batch=0.2):
    """What the server says: a look each second, as two polls do, and one after
    the end. Its two counts are made every 2 seconds, and the sender's is a
    ``batch`` old. The receiver works more and more late, up to ``behind``.
    ``clear``: Clear Stats after the looks of these seconds."""
    came = [n for n in range(RATE * seconds) if not lost(n)]
    rows = []
    for t in range(1, seconds):
        def received(second):
            late = min(behind, 0.3 + second / 5)
            return bisect_left(came, round(RATE * max(0, second - late)))
        counted = t // 2 * 2
        row = {"run": run, "asked": t, "tx": max(0, round(RATE * (counted - batch))),
               "rx": received(counted)}
        now = received(t)
        if now and known(t):
            row.update(seq_expected=came[now - 1] + 1, seq_missing=came[now - 1] + 1 - now)
        rows += [row] + ["clear"] * clear.count(t)
    return rows + [{"run": run, "asked": seconds, "tx": RATE * seconds, "rx": len(came),
                    "status": "Stopped", "rate": 0.0}]


def another_order():
    rows = looks(20)
    for row, late in zip(rows[5:8], (400, 400, 150)):
        row["seq_missing"] = late
    return rows


def restarted():
    second = looks(20, run="2")
    for row in second:
        row["asked"] += 20
    return looks(20, lambda n: n % 10 == 3) + second


STREAMS = {
    "healthy": looks(40),
    "behind": looks(60, behind=5),
    "0.5": looks(60, lambda n: n % 200 == 100),
    "0.5 behind": looks(60, lambda n: n % 200 == 100, behind=5),
    "0.1": looks(60, lambda n: n % 1000 == 500),
    "0.1 behind": looks(60, lambda n: n % 1000 == 500, behind=5),
    "outage": looks(40, lambda n: 10 * RATE <= n < 16 * RATE),
    "nothing": looks(20, lambda n: True),
    "order": another_order(),
    # 5 %, and 1 % from the packets on that come after the click
    "clear": looks(60, lambda n: n % 20 == 3 if n < 19700 else n % 100 == 50, clear=(20,)),
    "clear healthy": looks(40, clear=(15,), batch=1),
    "clear in outage": looks(40, lambda n: 10 * RATE <= n < 20 * RATE, clear=(15,)),
    "restart": restarted(),
    "later": looks(40, known=lambda t: t >= 20),
    "not any more": looks(40, known=lambda t: t < 20),
    **{f"older {batch} {percent}": looks(40, lost, known=lambda t: False, batch=batch)
       for batch in (0.02, 0.5, 1)
       for percent, lost in ((0, never), (0.5, lambda n: n % 200 == 7))},
}


@pytest.fixture(scope="module")
def table():
    """{stream: [(second, sent, received, Loss %, its colour, its tip)]}"""
    return run(ROWS + f"""
for name, rows in json.loads({json.dumps(json.dumps(STREAMS))}).items():
    seen = []
    for row in rows:
        if row == "clear":
            w.clear_cached_statistics()
            continue
        t = row.pop("asked")
        loss(row.pop("tx"), row.pop("rx"), stream_id=name, _asked_at=t, **row)
        cell = S.item(0, 10)
        seen.append([t] + shown() + [cell.foreground().color().name(), cell.toolTip()])
    say(**{{name: seen}})
""")


def claims(rows):
    """{second: %} of the looks that say it for sure."""
    return {row[0]: float(row[3].rstrip("%")) for row in rows if row[3][0].isdigit()}


def test_a_healthy_stream_shows_a_green_zero(table):
    rows = table["healthy"]
    assert rows[0][3] == "—", "nothing is counted yet"
    assert [r[3] for r in rows[1:]] == ["0.00%"] * (len(rows) - 1)
    assert len({r[4] for r in rows[1:]}) == 1 and rows[5][4] != table["0.5"][5][4]


def test_a_receiver_that_is_seconds_behind_loses_nothing(table):
    assert set(claims(table["behind"]).values()) == {0}
    assert {r[3] for r in table["behind"]} == {"—", "0.00%"}


@pytest.mark.parametrize("name", ["0.5", "0.5 behind", "0.1", "0.1 behind"])
def test_each_look_shows_the_loss(table, name):
    seen, real = claims(table[name]), float(name.split()[0])
    assert list(seen)[-55:] == list(range(6, 61)), "no dash and no ≤"
    for t, says in seen.items():
        packets = RATE * (t - (min(5, 0.3 + t / 5) if "behind" in name else 0.3))
        # One packet more or less, and two digits are shown.
        assert says == pytest.approx(real, abs=0.006 + 50 / packets), t
        assert says > 0
        if packets > 1500:
            assert says == pytest.approx(real, abs=0.05), t
    assert seen[60] == real
    assert "packets were not received" in table[name][30][5]


def test_an_outage_and_its_end(table):
    """Nothing comes from second 10 to 16."""
    seen = claims(table["outage"])
    assert all(seen[t] == 0 for t in range(2, 11))
    assert seen[14] == seen[15] == seen[16] == 100, "within two counts of the server"
    assert "Nothing is received now" in table["outage"][14][5]
    for t in range(17, 40):
        assert seen[t] == pytest.approx(600 / (t - 0.3), abs=0.01), "all of it, at once"
    assert seen[40] == 15


def test_nothing_comes_at_all(table):
    says = [r[3] for r in table["nothing"]]
    assert says[:3] == ["—"] * 3, "the receiver may only just begin"
    assert says[3:] == ["100.00%"] * 17


def test_packets_in_another_order(table):
    seen = claims(table["order"])
    assert seen[6] > 0 and seen[8] > 0
    assert all(seen[t] == 0 for t in (4, 5, *range(9, 21))), "they came later"


def test_clear_stats_while_it_runs(table):
    """No packet of before the click counts after it."""
    rows = table["clear"]
    assert claims(rows)[20] == pytest.approx(5, abs=0.02)
    for t, sent, received, says, *_ in rows[22:]:
        assert float(says.rstrip("%")) == pytest.approx(1, abs=0.05), t
        assert int(received.replace(",", "")) <= int(sent.replace(",", ""))
    # 19,800 were counted at the click.
    assert rows[-1][1:4] == ["40,200", "39,797", "1.00%"]


def test_clear_stats_of_a_healthy_stream(table):
    """The receiver has counted packets that the sender has not: a batch."""
    after = table["clear healthy"][15:]
    assert {r[3] for r in after} == {"0.00%"}
    assert all(sent == received for _t, sent, received, *_ in after)
    assert after[-1][1] == "27,000"


def test_clear_stats_during_an_outage(table):
    """Nothing comes from second 10 to 20, and the click is at 15."""
    rows = table["clear in outage"]
    seen = claims(rows)
    assert seen[19] == seen[20] == 100
    # 13,800 were counted at the click, so 6,200 are from after it.
    assert seen[30] == pytest.approx(620000 / (29700 - 13800), abs=0.02)
    assert rows[-1][1:4] == ["26,200", "20,000", "23.66%"]


def test_a_restart_begins_with_nothing(table):
    seen = claims(table["restart"])
    assert seen[20] == 10
    assert {says for t, says in seen.items() if t > 20} == {0}


def test_a_server_that_says_it_only_later_or_not_any_more(table):
    later, ends = claims(table["later"]), claims(table["not any more"])
    assert set(later) == set(range(20, 41)), "0.00% was not known before"
    assert set(ends) == {*range(2, 20), 40}
    assert {*later.values(), *ends.values()} == {0}


@pytest.mark.parametrize("batch", [0.02, 0.5, 1])
def test_an_older_server(table, batch):
    """It has only the two counts, and the sender's is up to a batch old: that
    hides loss, so it is not 0.00% before the stream has ended."""
    for real, at_the_end in ((0, "0.00%"), (0.5, "0.50%")):
        rows = table[f"older {batch} {real}"]
        assert not [r for r in rows[:-1] if r[3] == "0.00%"]
        for _t, _sent, _received, says, *_ in rows[8:-1]:
            assert says[0] == "≤" and float(says[2:-1]) >= real
        assert rows[-1][3] == at_the_end


TOO_SLOW = """
S.setSortingEnabled(False)
def slow(status, left_out, tx=100000, rx=70740, **more):
    loss(tx, rx, status=status, rate=5000.0 if status == "Running" else 0.0, rx_too_slow=True,
         **({} if left_out == "old" else {"rx_left_out": left_out}), **more)
    cell = S.item(0, 10); return [cell.text(), cell.foreground().color().name(), cell.toolTip()]
"""


def test_what_the_receiver_was_too_slow_for_may_not_be_lost():
    """At line rate the receiver of Scapy can't read all that comes. The table
    showed up to 40 % for a stream that lost nothing."""
    out = run(ROWS + TOO_SLOW + """
say(ended=[slow("Stopped", n, stream_id=f"s{n}") for n in (29260, 50000, 17160, 1, None, "old")])
rows = [slow("Running", 5000 * t // 4, 5000 * t, 5000 * t * 3 // 4, stream_id="r", _asked_at=t)
        for t in range(2, 24, 2)]
say(running=rows[-1], after=slow("Stopped", 30000, 120000, 90000, stream_id="r", _asked_at=30))
""")
    nothing, others, some, one, unknown, old = out["ended"]
    assert nothing[0] == others[0] == "0 – 29.26%" and nothing[1] == "#6b7280", "gray"
    assert "too slow for\n29,260 packets that came. The DPDK receiver is faster." in nothing[2]
    assert some[0] == "12.10 – 29.26%" and some[1] == "#f59e0b", "so much is lost for sure"
    assert one[0] == "29.26%"
    assert unknown[0] == old[0] == "≤ 29.26%" and "for some\npackets" in old[2]
    assert out["running"][0].startswith("0 – ") and out["running"][1] == "#6b7280"
    assert out["after"][0] == "0 – 25.00%"


def test_the_column_is_sorted_by_the_number():
    from PyQt5.QtWidgets import QApplication
    from traffic_client.statistics_section import _make_numeric_item
    assert QApplication.instance() or True
    five, ten = _make_numeric_item("5.00%", 5.0), _make_numeric_item("0 – 10.00%", 10.0)
    assert five < ten and not ten < five
