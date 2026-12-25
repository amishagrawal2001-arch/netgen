"""Loss % of a stream. The receiver counts a packet up to half a second after
it was sent: that is not loss, and it must not hide real loss either."""
import random

import pytest

pytest.importorskip("PyQt5")
from tests.ui_streams import run  # noqa: E402
from traffic_client.statistics_section import StreamLoss  # noqa: E402

RATES = [100, 1000, 10_000_000]


def follow(rate, seconds, lost, seed, dpdk=False):
    """What each look says, a look every 2 s and one after the end, as
    [(second, %, is it sure, % that is lost up to then)]. ``lost(t)``: the
    share that is lost at that second."""
    chance, step = random.Random(seed), 0.01
    came = [0.0]
    for n in range(int(seconds / step)):
        came.append(came[-1] + rate * step * (1 - lost(n * step)))

    def received(second):
        return int(came[min(len(came) - 1, max(0, round(second / step)))])
    loss, looks = StreamLoss("run 1"), []
    row = {"started_at": "run 1", "status": "Running", "tx_rate": rate,
           "rx_engine": "dpdk" if dpdk else "scapy"}
    for t in range(2, seconds, 2):
        # A DPDK receiver is read later than the sender, not earlier.
        read = [t + chance.uniform(0, .9)] * 2 if dpdk else [t - chance.uniform(0, .5)]
        for n, second in enumerate(read):
            says = loss.read(dict(row, _asked_at=t + n), int(rate * t),
                             received(second + n))
        real = 100 - received(t) * 100 / int(rate * t)
        looks.append((t, says[0], says[1], real))
    sent = int(rate * seconds)
    says = loss.read(dict(row, status="Stopped", tx_rate=0, _asked_at=seconds + 2),
                     sent, received(seconds))
    return looks, says, 100 - received(seconds) * 100 / sent


@pytest.mark.parametrize("dpdk", [False, True])
@pytest.mark.parametrize("rate", RATES)
def test_a_healthy_stream_shows_no_loss(rate, dpdk):
    for seed in range(20):
        looks, end, _ = follow(rate, 100, lambda t: 0, seed, dpdk)
        assert not [l for l in looks if l[1] and l[2]], "that would be a claim"
        assert end[:2] == (0, True)


@pytest.mark.parametrize("dpdk", [False, True])
@pytest.mark.parametrize("percent", [0.1, 0.5])
@pytest.mark.parametrize("rate", RATES)
def test_small_loss_is_never_hidden(rate, percent, dpdk):
    for seed in range(20):
        looks, end, real = follow(rate, 100, lambda t: percent / 100, seed, dpdk)
        for t, says, sure, so_far in looks:
            if t < 8:
                continue
            assert says >= 0.005, "0.00% after a few seconds"
            # "At most" is true but for a packet, and a claim is close.
            assert abs(says - so_far) < 60 / t if sure else (
                says > so_far - 0.001 - 150 / (rate * t))
        assert end[1] and end[0] == pytest.approx(real)


@pytest.mark.parametrize("rate", RATES)
def test_the_loss_of_now_and_what_stays(rate):
    for seed in range(20):
        # Nothing arrives from second 6 to 9.
        looks, end, real = follow(rate, 60, lambda t: 6 <= t < 9, seed)
        seen = {t: (says, sure) for t, says, sure, _ in looks}
        assert not any(seen[t][0] and seen[t][1] for t in (2, 4, 6))
        assert max(seen[8][0], seen[10][0]) > 70 and seen[10][1]
        assert all(says and sure for t, (says, sure) in seen.items() if t >= 10)
        assert seen[58][0] == pytest.approx(300 / 58, abs=1)
        assert end[1] and end[0] == pytest.approx(real) and round(real) == 5


@pytest.mark.parametrize("dpdk", [False, True])
@pytest.mark.parametrize("rate", RATES)
def test_nothing_arrives(rate, dpdk):
    for seed in range(20):
        looks, end, _ = follow(rate, 20, lambda t: 1, seed, dpdk)
        assert [l[1:3] for l in looks[dpdk:]] == [(100, True)] * (9 - dpdk)
        assert end[:2] == (100, True)
        looks, end, real = follow(rate, 30, lambda t: t >= 10, seed, dpdk)
        # Within two polls, and then it stays.
        assert all(says == 100 and sure for t, says, sure, _ in looks if t > 13)
        assert end[0] == pytest.approx(real)


def test_a_new_run_a_late_answer_and_an_older_server():
    loss = StreamLoss()

    def says(asked, tx, rx, status="Running", run="1", **more):
        return loss.read(dict({"_asked_at": asked, "started_at": run, "tx_rate": 1000,
                               "status": status}, **more), tx, rx)[:2]
    assert says(1, 9000, 0) == (100, True)
    assert says(2, 9000, 9000, "Stopped") == (0, True)
    assert says(3, 9500, 9000, "Stopped") == (pytest.approx(100 / 19), True)
    assert says(4, 2000, 2000, run="2") == (0, True)
    assert says(3, 9500, 9000, "Stopped") == (0, True), "a late answer"
    assert says(5, 1000, 0, run="2") == (100, True), "it counts from 0 again"
    # The count of a DPDK receiver is gone when the stream has ended.
    last = [says(6 + n, 30000 + 2000 * n, 31900 + 2000 * n, run="3", rx_engine="dpdk")
            for n in range(5)][-1]
    assert 0 < last[0] < 0.5 and last[1] is False
    assert says(20, 38500, 0, "Stopped", run="3") == last


ROWS = """
S = w.stream_statistics_table
w.poll_stream_stats = w.fetch_and_update_statistics = lambda *a, **k: None
pump(1.5)
asked = [w.__dict__.get("n", 0)]
def loss(tx, rx, status="Running", rate=1000.0, run="1", **more):
    asked[0] += 1
    w.update_stream_statistics_table([dict({
        "stream_id": "x", "stream_name": "x", "interface": "ens1f0np0",
        "status": status, "tx_count": tx, "rx_count": rx, "started_at": run,
        "tx_rate": rate, "rx_rate": rate, "flow_tracking_enabled": True,
        "_asked_at": asked[0]}, **more)])
    return S.item(0, 10).text()
def shown():
    return [S.item(0, c).text() for c in (3, 4, 10)]
"""


def test_the_table_shows_the_loss_of_the_counts():
    out = run(ROWS + """
say(small=[loss(1000 * s, 995 * s) for s in (2, 4, 6, 8, 90)],
    small_tip=S.item(0, 10).toolTip(),
    small_end=loss(90000, 89550, "Stopped", 0.0),
    small_end_tip=S.item(0, 10).toolTip())
# 15 % now, which the counts since the start do not say.
[loss(50000 + 1000 * s, 50000 + 850 * s, run="2") for s in (2, 4, 6)]
say(now=loss(58000, 56800, run="2"), end=loss(62000, 60850, "Stopped", 0.0, run="2"))
say(all_lost=[loss(400, 0, "Stopped", 0.0, run="3"), loss(4000, 0, run="4"),
              loss(4000, 0, "Stopped", 0.0, run="4")],
    few=[loss(10**8, 10**8 - 3, "Stopped", 0.0, run="5"), loss(10**8, 10**8, run="6")],
    no_tracking=loss(9000, 0, run="7", flow_tracking_enabled=False))
""")
    assert out["small"][:3] == ["—"] * 3, "not known yet"
    assert out["small"][3:] == ["≤ 0.50%"] * 2
    assert "At most 450 of 90,000 packets" in out["small_tip"]
    assert out["small_end"] == "0.50%" and "450 of 90,000" in out["small_end_tip"]
    assert out["now"] == "15.00%" and out["end"] == "1.85%"
    assert out["all_lost"] == ["100.00%"] * 3
    assert out["few"] == ["< 0.01%", "0.00%"]
    assert out["no_tracking"] == "—"


def test_loss_after_clear_stats():
    out = run(ROWS + """
def clear():
    w.clear_cached_statistics(); return shown()
# 5,000 were lost, and 300 are on their way at the click.
[loss(20000 + 2000 * n, 14700 + 2000 * n) for n in range(4)]
say(lossy=loss(28000, 22700), click=clear(), same=loss(28000, 22700) and shown())
say(after=[loss(30000, 25000) and shown(), loss(32000, 26800) and shown()],
    after_end=loss(33000, 28000, "Stopped", 0.0) and shown())
# A healthy one, then a real loss of 0.5 %.
loss(10000, 9600, run="2"); clear()
say(healthy=[loss(10000 + 2000 * n, 9900 + 2000 * n, run="2") and shown() for n in (1, 2)])
[loss(14000 + 2000 * n, 13900 + 1990 * n, run="2") for n in range(1, 5)]
say(lost=loss(24000, 23950, "Stopped", 0.0, run="2") and shown())
# A stream that has ended stays at 0, and the next run counts from 0.
say(ended=clear(), still=loss(24000, 23950, "Stopped", 0.0, run="2") and shown(),
    next=loss(30000, 30000, run="3") and shown())
# A DPDK receiver is read later than the sender.
[loss(2000 * n, 2000 * n + 1500, run="4", rx_engine="dpdk") for n in (4, 5)]; clear()
say(dpdk=[loss(2000 * n, 2000 * n + 1500, run="4", rx_engine="dpdk") for n in range(6, 10)],
    dpdk_end=loss(20000, 20000, "Stopped", 0.0, run="4", rx_engine="dpdk"))
loss(1000, 0, run="5"); clear(); say(soon=loss(5000, 4000, run="5") and shown())
""")
    assert out["lossy"] not in ("—", "0.00%")
    assert out["click"] == ["0", "0", "—"] and out["same"] == ["0", "0", "—"]
    # What arrives after the click was sent before it.
    assert [r[:2] for r in out["after"]] == [["2,000", "2,000"], ["4,000", "3,800"]]
    assert out["after_end"][:2] == ["5,000", "5,000"]
    assert not any(r[2][0].isdigit() and r[2] != "0.00%"
                   for r in out["after"] + [out["after_end"]]), "that is not from now"
    assert [r[:2] for r in out["healthy"]] == [["2,000", "2,000"], ["4,000", "4,000"]]
    assert out["lost"][2] not in ("—", "0.00%"), "real loss since the click"
    assert out["ended"] == out["still"] == ["0", "0", "—"]
    assert out["next"] == ["30,000", "30,000", "0.00%"]
    assert not any(text[0].isdigit() and text != "0.00%" for text in out["dpdk"])
    assert out["dpdk_end"] == "0.00%"
    assert out["soon"] == ["4,000", "4,000", "—"], "nothing of before the click"
