"""Loss % of a stream when the server does not say what is missing: an older
one, or a DPDK receiver counts. The receiver counts a packet up to half a
second after it was sent: that is not loss, and it must not hide real loss
either. With a server that says it: test_ui_exact_loss.py."""
import random

import pytest

pytest.importorskip("PyQt5")
from tests.ui_streams import run  # noqa: E402
from traffic_client.statistics_section import StreamLoss  # noqa: E402

RATES = [100, 1000, 10_000_000]
# Who sends and who receives. "numbers": Scapy at a server that can number the
# packets, but not those of this stream. It sends ten batches a second.
WORKERS = pytest.mark.parametrize("tx, rx", [
    ("numbers", "scapy"),
    ("scapy", "scapy"), ("scapy", "dpdk"), ("dpdk", "scapy"), ("dpdk", "dpdk")])


def follow(rate, seconds, lost, seed, tx="scapy", rx="scapy"):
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
    row = {"started_at": "run 1", "status": "Running", "rx_engine": rx,
           "dpdk_enable": tx == "dpdk"}
    if tx == "numbers":
        row.update(seq_expected=None, seq_missing=None)
    tick = {"tx": chance.random(), "rx": chance.random()}

    def told(worker, second):
        """A DPDK worker says its count once a second."""
        return int(second - tick[worker]) + tick[worker]
    for t in range(2, seconds, 2):
        count = told("tx", t) if tx == "dpdk" else (
            t - chance.uniform(0, .1) if tx == "numbers" else t)
        # The first rate is too low when the stream began a little later.
        row["tx_rate"] = rate * (chance.uniform(.4, 1) if t == 2 else 1)
        # A DPDK receiver is read when the client asks, after the sender.
        later = chance.uniform(0, .9)
        read = ([told("rx", t + later), told("rx", t + later + 1)]
                if rx == "dpdk" else [t - chance.uniform(0, .5)])
        for n, second in enumerate(read):
            says = loss.read(dict(row, _asked_at=t + n), int(rate * count),
                             received(second))
        real = 100 - received(count) * 100 / int(rate * count)
        looks.append((t, says[0], says[1], real))
    sent = int(rate * seconds)
    says = loss.read(dict(row, status="Stopped", tx_rate=0, _asked_at=seconds + 2),
                     sent, received(seconds))
    return looks, says, 100 - received(seconds) * 100 / sent


@WORKERS
@pytest.mark.parametrize("rate", RATES)
def test_a_healthy_stream_shows_no_loss(rate, tx, rx):
    for seed in range(20):
        looks, end, _ = follow(rate, 100, lambda t: 0, seed, tx, rx)
        assert not [l for l in looks if l[1] and l[2]], "that would be a claim"
        assert end[:2] == (0, True)


def test_ten_batches_a_second_make_the_estimate_smaller():
    """"≤ 10%" stood at a stream that lost nothing."""
    def at_8_s(tx):
        return max(follow(200, 30, lambda t: 0, seed, tx)[0][3][1] for seed in range(20))
    assert at_8_s("numbers") < 8 < 11 < at_8_s("scapy")


@WORKERS
@pytest.mark.parametrize("percent", [0.1, 0.5, 5])
@pytest.mark.parametrize("rate", RATES)
def test_loss_is_never_hidden(rate, percent, tx, rx):
    for seed in range(20):
        looks, end, real = follow(rate, 100, lambda t: percent / 100, seed, tx, rx)
        for t, says, sure, so_far in looks:
            packet = 0.001 + 150 / (rate * t)
            if t < 8:
                assert says != 0 or so_far < packet, "0.00% at the start"
                continue
            assert says >= 0.005, "0.00% after a few seconds"
            # "At most" is true but for a packet, and a claim is close.
            assert says > so_far - packet if not sure else (
                so_far / 2 - packet < says < 2 * so_far + packet)
        assert end[1] and end[0] == pytest.approx(real)


def test_the_loss_after_an_outage():
    """Nothing arrives for 3 seconds. The looks before say nothing of that."""
    loss = StreamLoss("1")
    for t in range(2, 40, 2):
        real = 1000 * min(3, max(0, t - 20))
        says, sure, _ = loss.read(
            {"started_at": "1", "status": "Running", "tx_rate": 1000,
             "rx_engine": "dpdk", "_asked_at": t}, 1000 * t, 1000 * t + 500 - real)
        if t > 22:
            assert says > 300 / t if not sure else says > 200 / t, t
            assert says < 700 / t, t


def test_a_claim_that_was_wrong_does_not_stay():
    """The server was busy once: the count of the receiver was 4 s old."""
    loss, says = StreamLoss("1"), []
    for t in range(2, 60, 2):
        says.append(loss.read({"started_at": "1", "status": "Running", "tx_rate": 1000,
                               "rx_engine": "dpdk", "_asked_at": t},
                              1000 * t, 1000 * (t - 4 if t == 20 else t + 1))[:2])
    assert says[9][0] and says[9][1], "4,000 packets were missing"
    assert not [says for says in says[11:] if says[0] and says[1]]


@pytest.mark.parametrize("rate", RATES)
def test_the_loss_of_now_and_what_stays(rate):
    for seed in range(20):
        # Nothing arrives from second 6 to 9.
        looks, end, real = follow(rate, 60, lambda t: 6 <= t < 9, seed)
        seen = {t: (says, sure) for t, says, sure, _ in looks}
        assert not any(seen[t][0] and seen[t][1] for t in (2, 4, 6))
        assert max(seen[8][0], seen[10][0]) > 65 and seen[10][1]
        assert all(says and sure for t, (says, sure) in seen.items() if t >= 10)
        # Up to 1 s of what was sent is not in the count of the sender.
        assert seen[58][0] == pytest.approx(300 / 58, abs=1.2)
        assert end[1] and end[0] == pytest.approx(real) and round(real) == 5


@WORKERS
@pytest.mark.parametrize("rate", RATES)
def test_nothing_arrives(rate, tx, rx):
    late = (rx == "dpdk") + (tx == rx == "dpdk")    # looks
    for seed in range(20):
        looks, end, _ = follow(rate, 20, lambda t: 1, seed, tx, rx)
        # At the first look the receiver may only just begin.
        assert looks[0][1] is None
        assert [l[1:3] for l in looks[max(1, late):]] == [(100, True)] * (9 - max(1, late))
        assert end[:2] == (100, True)
        looks, end, real = follow(rate, 30, lambda t: t >= 10, seed, tx, rx)
        # Within two or three polls, and then it stays.
        assert all(says == 100 and sure for t, says, sure, _ in looks
                   if t > 11 + 2 * max(1, late))
        assert end[0] == pytest.approx(real)


def test_a_new_run_a_late_answer_and_an_older_server():
    loss = StreamLoss()

    def says(asked, tx, rx, status="Running", run="1", **more):
        return loss.read(dict({"_asked_at": asked, "started_at": run, "tx_rate": 1000,
                               "status": status}, **more), tx, rx)[:2]
    assert says(1, 7000, 0) == (None, True), "the receiver may only just begin"
    assert says(1.5, 9000, 0) == (100, True)
    assert says(2, 9000, 9000, "Stopped") == (0, True)
    assert says(3, 9500, 9000, "Stopped") == (pytest.approx(100 / 19), True)
    assert says(4, 2000, 2000, run="2") == (None, True)
    assert says(3, 9500, 9000, "Stopped") == (None, True), "a late answer"
    assert says(5, 1000, 0, run="2") == (None, True)
    assert says(5.5, 3000, 0, run="2") == (100, True), "it counts from 0 again"
    assert says(5.4, 0, 0, run="2b") == (None, True), "a late answer, but of the next run"
    # The count of a DPDK receiver is gone when the stream has ended.
    last = [says(6 + n, 30000 + 2000 * n, 31900 + 2000 * n, run="3", rx_engine="dpdk")
            for n in range(5)][-1]
    assert 0 < last[0] < 4 and last[1] is False
    assert says(20, 38500, 0, "Stopped", run="3") == last
    # The DPDK receiver ended, so the kernel counts.
    says(21, 2000, 2500, run="4", rx_engine="dpdk")
    assert says(22, 4000, 4000, run="4", rx_engine="scapy") == (None, True)
    assert says(23, 6000, 6000, run="4", rx_engine="scapy",
                seq_expected=6100, seq_missing=0) == (0, True)


def test_the_counts_of_one_moment_tell_it_early():
    """"≤ 14.14%" stood at a stream at line rate that lost nothing."""
    def says(sent, came, unsure, asked, loss=StreamLoss("1"), **more):
        return loss.read(dict({
            "started_at": "1", "status": "Running", "tx_rate": 32e6, "rx_engine": "dpdk", "dpdk_enable": True,
            "rx_interface": "eth1 on TG 1", "_asked_at": asked, "at_once": [sent, came, unsure]}, **more),
            sent + 30_000_000, came, **({"at_click": more["click"]} if "click" in more else {}))
    share, sure, text = says(600_000_000, 599_900_000, 300_000, 20)
    assert share == pytest.approx(0.0667, abs=.001) and not sure and text.startswith("At most 400,000 of")
    share, sure, text = says(700_000_000, 693_000_000, 300_000, 22)
    assert (share, sure) == (pytest.approx(1), True) and text.startswith("About 7,000,000 of 700,000,000")
    # Clear Stats was at the first look.
    assert says(700_000_000, 599_900_000, 300_000, 24, click=(600_000_000, 100_000, 300_000))[:2] == (100, True)
    # What it was at the click is not known: only the two counts are left.
    assert not says(700_000_000, 693_000_000, 300_000, 26, click=False)[2].startswith("About 7,000,000")
    # The end: every packet is known.
    assert says(0, 899_000_000, 0, 28, status="Stopped", tx_rate=0, at_once=None)[1] is True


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
# Half of them now, which the counts since the start do not say.
[loss(50000 + 1000 * s, 50000 + 500 * s, run="2") for s in (2, 4, 6)]
say(now=loss(58000, 54000, run="2"), end=loss(62000, 60850, "Stopped", 0.0, run="2"))
say(all_lost=[loss(400, 0, "Stopped", 0.0, run="3"), loss(2000, 0, run="4"),
              loss(4000, 0, run="4"), loss(4000, 0, "Stopped", 0.0, run="4")],
    few=[loss(10**8, 10**8 - 3, "Stopped", 0.0, run="5"),
         loss(10**8, 10**8, "Stopped", 0.0, run="6")],
    no_tracking=loss(9000, 0, run="7", flow_tracking_enabled=False))
""")
    assert out["small"][:3] == ["—"] * 3, "not known yet"
    # 40 of 8,000, and up to 1,000 that the sender has not counted yet
    assert out["small"][3:] == ["≤ 13.01%", "≤ 1.61%"]
    assert "At most 1,451 of 90,000 packets" in out["small_tip"]
    assert out["small_end"] == "0.50%" and "450 of 90,000" in out["small_end_tip"]
    assert out["now"] == "50.00%" and out["end"] == "1.85%"
    assert out["all_lost"] == ["100.00%", "—", "100.00%", "100.00%"]
    assert out["few"] == ["< 0.01%", "0.00%"]
    assert out["no_tracking"] == "—"


def test_it_says_when_the_packets_got_lost_in_the_receiving_card():
    out = run(ROWS + """
card = {"came": 1000, "dropped": 30, "no_room": 20, "linux": 950}
end = dict(status="Stopped", rate=0.0, rx_interface="ens2")
say(some=loss(1000, 950, rx_card=card, **end) and S.item(0, 10).toolTip(),
    none=loss(1000, 1000, run="2", rx_card=card, **end) and S.item(0, 10).toolTip(),
    one=[loss(1000, 950, run=f"6{n}", rx_card=card, one_flow=n < 2, rx_engine=eng, **end) and
         "source port count up" in S.item(0, 10).toolTip() for n, eng in enumerate(("dpdk", "scapy", "dpdk"))],
    wire=loss(1000, 950, run="3", rx_card={"came": 950, "linux": 950}, **end) and S.item(0, 10).toolTip(),
    kept=loss(1000, 0, run="4", rx_card={"came": 1000, "linux": 0}, **end) and S.item(0, 10).toolTip(),
    cell=loss(3000, 0, run="5", wire_delivery_warning={"reason": "card", "summary": "The card"}) and
         S.item(0, 4).toolTip())
""")
    assert out["some"] == (
        "50 of 1,000 packets were not received.\n\nThe card of ens2 had no room for 50 frames since "
        "the stream began.\nThese are lost in the receiving server, not in the network.")
    assert out["none"] == "0 of 1,000 packets were not received."
    assert out["one"] == [True, False, False]
    assert out["wire"] == "50 of 1,000 packets were not received."
    assert "gave Linux none" in out["kept"] and out["cell"] == "The card"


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
    next=loss(30000, 30000, run="3") and shown(),
    next_end=loss(31000, 31000, "Stopped", 0.0, run="3") and shown())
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
    assert out["next"] == ["30,000", "30,000", "—"]
    assert out["next_end"] == ["31,000", "31,000", "0.00%"]
    assert not any(text[0].isdigit() and text != "0.00%" for text in out["dpdk"])
    assert out["dpdk_end"] == "0.00%"
    assert out["soon"] == ["4,000", "4,000", "—"], "nothing of before the click"


def test_the_counts_after_clear_stats_with_dpdk():
    """The workers say their counts once a second: the one of the sender is 1 s
    old here, the one of the receiver 0.3 s."""
    out = run(ROWS + """
def stream(lost, run, rx_engine):
    seen, now = [], dict(run=run, rx_engine=rx_engine, dpdk_enable=True)
    def look(t, **more):
        loss(1000 * t - 1000, 1000 * t - 300 - lost * max(0, t - 30), **now, **more)
        seen.append(shown())
    for t in range(4, 31, 2): look(t)
    w.clear_cached_statistics(); seen = []
    for t in range(32, 61, 2): look(t)
    loss(60000, 60000 - 30 * lost, "Stopped", 0.0, **now)
    return seen + [shown()]
say(healthy=stream(0, "1", "dpdk"), lossy=stream(10, "2", "dpdk"),
    kernel=stream(0, "3", "scapy"), heavy=stream(200, "4", "dpdk"))
""")
    for name in ("healthy", "kernel"):
        assert [r[:2] for r in out[name][:3]] == [[n, n] for n in ("2,000", "4,000", "6,000")]
        assert out[name][-2][:2] == ["30,000", "30,000"]
        assert out[name][-1] == ["31,000", "30,300", "0.00%"]
        assert not any(r[2][0].isdigit() for r in out[name][:-1]), "invented loss"
    assert out["lossy"][-1] == ["31,000", "30,000", "≤ 0.97%"]
    # 6,000 were lost: 20 % of the 30,000 that were sent after the click.
    assert out["heavy"][-1] == ["31,000", "24,300", "19.35%"]


def test_the_loss_fits_its_column():
    """The columns get their width at the first look, when Loss % is a dash."""
    out = run(ROWS + """
tab("Stream Statistics"); pump(.3)
def fits():
    return S.sizeHintForIndex(S.model().index(0, 10)).width() <= S.columnWidth(10)
say(first=loss(2000, 1990), seen=[[loss(1000 * t, 850 * t, dpdk_enable=t < 20), fits()]
                                  for t in range(4, 40, 2)])
say(ended=[loss(40000, 34050, "Stopped", 0.0), fits()])
""")
    assert out["first"] == "—"
    assert out["ended"][0] == "14.88%"
    assert all(fits for _text, fits in out["seen"] + [out["ended"]]), out["seen"]


def test_a_stream_that_has_sent_all_is_finishing():
    """Some cards need 5 to 8 s to close: a stream of 5 s was "Running" 10 s."""
    out = run("""
w.poll_stream_stats = w.fetch_and_update_statistics = lambda *a, **k: None
def status(**row):
    w.update_stream_statistics_table([dict(
        stream_id="a1", stream_name="a1", interface="eth0", status="running", tx_count=9, rx_count=9,
        tx_rate=0, rx_rate=0, flow_tracking=False, started_at="1", **row)])
    cell = w.stream_statistics_table.item(0, 11)
    return [cell.text(), cell.toolTip()]
say(runs=status(), ends=status(all_sent=True))
""")
    assert out["runs"] == ["Running", ""]
    assert out["ends"][0] == "Finishing" and "All packets are sent" in out["ends"][1]


def test_no_loss_is_made_up_when_the_other_server_counts_no_more():
    """It said "≤ 100.00%" and that the receiver was too slow."""
    out = run(ROWS + """
gone = dict(loss_not_known="netgen was restarted on the receiving server")
say(before=loss(5000, 5000), gone=loss(33800, 19200, **gone), tip=S.item(0, 10).toolTip(),
    end=loss(40000, 19200, "Stopped", 0.0, **gone), new=loss(2000, 2000, run="2"))
""")
    assert (out["gone"], out["end"]) == ("—", "—")
    assert out["tip"] == "The loss is not known: netgen was restarted on the receiving server."
    assert out["new"] in ("—", "0.00%")


def test_a_count_that_has_grown_is_not_cut_off():
    """The columns got their width from the first row, and "239,8…" was left of
    the count of a stream at line rate."""
    out = run(ROWS + """
def fits(c):
    return S.columnWidth(c) >= S.sizeHintForColumn(c)
loss(2, 2)
first = S.columnWidth(3)
loss(239812345678, 239812345678, rate=99000000.0)
say(grows=[first < S.columnWidth(3), fits(3), fits(4), fits(11)])
wide = S.columnWidth(3)
loss(3, 3, run="2"); say(stays=S.columnWidth(3) == wide)
S.setColumnWidth(3, 40)
loss(239812345678, 239812345678, run="2"); say(by_hand=S.columnWidth(3))
""")
    assert out["grows"] == [True] * 4 and out["stays"] and out["by_hand"] == 40
