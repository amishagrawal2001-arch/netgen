"""What the DPDK receiver (rx_worker.c) counts. The real program runs with the
stand-in for DPDK and the card in dpdk_standin/."""
import json
import signal
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dpdk_workers  # noqa: E402
from dpdk_workers import SOURCES, receive, send, udp_frame  # noqa: E402

pytestmark = pytest.mark.skipif(not dpdk_workers.COMPILER, reason="no C compiler here")
FLOWS = [udp_frame(64, src_port=port) for port in range(1000, 1200)]
LONG = [udp_frame(size) for size in (64, 1518, 1600, 2048, 2049, 9000, 9230)] * 10
NVIDIA, FAST = dict(driver="mlx5_core"), 131_000_000


def configured(run):
    return [line for line in run.log if line.startswith("configure ")]


@pytest.mark.parametrize("card, rss", (("mlx5", "3afbc"), ("bnxt", "d34"), ("intel", "38d34")))
def test_it_starts_on_cards_with_fewer_kinds_of_rss(card, rss):
    """It asked every card for all that NVIDIA cards can do, and ended."""
    run = receive(FLOWS, dict(card=card), queues=4).stop(after=1.2)
    assert run.rc == 0 and run.summary["rx_pkts"] == 200, run.err
    line, = configured(run)
    assert line.startswith("configure rxq=4 ") and f" mq=1 rss={rss} " in line


def test_it_asks_for_no_more_than_the_card_has():
    """1024 descriptors and no RSS, 4 queues instead of 8, and 1 queue."""
    runs = {name: receive(FLOWS, card, queues=8) for name, card in (
        ("plain", dict(card="plain")), ("few", dict(queues=4)), ("one", dict(card="bnxt", queues=1)))}
    for name, run in runs.items():
        assert run.stop(after=0.4).rc == 0 and run.summary["rx_pkts"] == 200, (name, run.err)
        queues = {"plain": 1, "few": 4, "one": 1}[name]
        assert configured(run)[0].startswith(f"configure rxq={queues} ")
        assert f"rx-queues=8 clamped to {queues}\n" in run.err


def test_a_queue_that_no_core_reads_is_not_used():
    """Its packets were missing in the count."""
    run = receive(FLOWS, queues=4, lcores=3).stop(after=1.2)
    assert run.summary["rx_pkts"] == 200 and configured(run)[0].startswith("configure rxq=2 ")


@pytest.mark.parametrize("card", (
    dict(card="mlx5"), dict(card="mlx5", old_mlx5=1), dict(card="bnxt"), dict(card="intel"), dict(card="plain")))
def test_long_frames_are_counted(card):
    """Those above 1518 bytes were shown as lost although they came."""
    run = receive(LONG, card).stop(after=1.2)
    assert run.rc == 0 and run.err.count("not counted") == 0
    assert (run.summary["rx_pkts"], run.summary["hw_ierrors"]) == (70, 0)
    assert run.summary["rx_bytes"] == sum(map(len, LONG))
    assert run.log[-1] == "cleanup linux_mtu=1500"          # as before


def test_the_mtu_of_linux_is_put_back():
    for card in (dict(linux_mtu=9000), dict(linux_mtu=9500), dict(linux_mtu=9000, old_mlx5=1)):
        run = receive(LONG, card).stop(after=0.4)
        assert run.summary["rx_pkts"] == 70
        assert run.log[-1] == f"cleanup linux_mtu={card['linux_mtu']}"


def test_not_when_somebody_else_has_changed_it():
    run = receive(LONG, dict(linux_mtu=2000, mtu_lost=0.3)).stop(after=0.8)
    assert run.log[-1] == "cleanup linux_mtu=1500"


@pytest.mark.parametrize("more", ({}, NVIDIA))
@pytest.mark.parametrize("vlan", (9000, 4000, 1500))
def test_a_card_and_its_vlans_keep_a_large_mtu(more, vlan):
    """The stream has short frames only. The MTU went to 1500 while the port
    started, a second long: the card threw away the long frames of the other
    streams, two million of them at 200 Gbit/s, and they were shown as lost."""
    run = receive(FLOWS, dict(linux_mtu=9000, vlan_mtu=vlan, **more), queues=2, frame_size=64,
                  rate_pps=FAST).stop(after=0.8)
    assert run.rc == 0 and run.summary["rx_pkts"] == 200 and "again" not in run.err, run.err
    assert "rx queue size=16384" in run.log and " mtu=1500" in configured(run)[0]
    assert not [line for line in run.log if "sets mtu" in line or "set_mtu" in line]
    assert run.log[-2:] == [f"vlan mtu={vlan}", "cleanup linux_mtu=9000"]


@pytest.mark.parametrize("order", ("first ends first", "last ends first"))
@pytest.mark.parametrize("kinds", (("rx", "rx"), ("tx", "rx"), ("rx", "tx"), ("tx", "tx")))
def test_long_frames_keep_the_mtu_until_the_last_stream_ends(tmp_path, kinds, order):
    """The first one put the MTU back when it ended, and from then on the card
    threw away all frames of the other: 100 % loss, with no reason told."""
    mtu = tmp_path / "mtu"
    mtu.write_text("1500")
    card = dict(mtu_file=mtu)
    runs = []
    for kind in kinds:
        runs.append(receive(LONG, card, frame_size=9000) if kind == "rx" else
                    send(card, size=9000, pps=100))
        runs[-1].runs(0.3)
        assert int(mtu.read_text()) >= 8982
    # One with short frames comes and goes meanwhile.
    assert receive(FLOWS, card, frame_size=64).stop(after=0.4).summary["rx_pkts"] == 200
    if order == "last ends first":
        runs.reverse()
    runs[0].stop()
    time.sleep(0.2)
    assert int(mtu.read_text()) >= 8982
    runs[1].stop()
    assert int(mtu.read_text()) == 1500
    # The next one does not go by the notes of those before.
    mtu.write_text("4000")
    receive(LONG, card, frame_size=9000).stop(after=0.3)
    assert int(mtu.read_text()) == 4000


def test_a_stream_with_short_frames_does_not_put_back_a_mtu(tmp_path):
    """It came while another one had it at 9216, and stayed longer."""
    mtu = tmp_path / "mtu"
    mtu.write_text("9216")
    run = receive(FLOWS, dict(mtu_file=mtu), frame_size=64)
    run.runs(0.3)
    mtu.write_text("1500")
    assert run.stop().rc == 0 and mtu.read_text() == "1500"


def test_both_programs_treat_the_mtu_alike():
    texts = [(SOURCES / name / f"{name}.c").read_text(encoding="utf-8").split("/* ---- The MTU of the port.")[1]
             .split("/* ---- until here ---- */")[0] for name in ("rx_worker", "tx_worker")]
    assert texts[0] == texts[1] and len(texts[0]) > 3000


@pytest.mark.parametrize("card, long_ones", (
    (dict(max_mtu=1500), 0), (dict(keeps_mtu=1), 0), (dict(keeps_mtu=1, old_mlx5=1), 0),
    (dict(keeps_mtu=1, linux_mtu=9000), 4), (dict(card="intel", max_mtu=1500), 0),
    (dict(card="intel", max_mtu=2000), 1)))
def test_a_card_that_refuses_long_frames_counts_the_others(card, long_ones):
    run = receive(LONG, card).stop(after=0.6)
    assert run.rc == 0, run.err
    assert run.summary["rx_pkts"] == 10 * (2 + long_ones)
    assert run.log[-1] == f"cleanup linux_mtu={card.get('linux_mtu', 1500)}"
    assert ("not counted" in run.err) == (long_ones == 0)


def test_long_frames_leave_memory_for_the_sender():
    """The buffers for them take three times as much. With few huge pages the
    sender, which starts later, would not get its own."""
    runs = {mb: receive(LONG, dict(memory_mb=mb), queues=2) for mb in (150, 300)}
    pools = {}
    for mb, run in runs.items():
        run.stop(after=0.6)
        pools[mb], = [line for line in run.log if line.startswith("pool ")]
    assert pools[150] == "pool rxmbuf n=16382 room=2176"
    assert pools[300] == "pool rxmbuf_jumbo n=10238 room=10368"
    assert runs[150].summary["rx_pkts"] == 20 and runs[300].summary["rx_pkts"] == 70
    assert "too few free huge pages for long frames\nframes above 1518 bytes are not counted" in runs[150].err


@pytest.mark.parametrize("sig", (signal.SIGINT, signal.SIGTERM))
def test_a_stop_cleans_up_and_gives_the_last_count(sig):
    run = receive(FLOWS).stop(after=0.5, sig=sig)
    assert run.rc == 0 and run.summary["rx_pkts"] == 200
    assert run.log[-4:] == ["set_mtu 1500", "driver sets mtu 1500", "close", "cleanup linux_mtu=1500"]


MIXED = [udp_frame(64), udp_frame(64, dst_port=5), udp_frame(9000, vlan=7), udp_frame(64, vlan=8)] * 10


@pytest.mark.parametrize("card", (dict(card="bnxt"), dict(no_isolate=1), dict(no_rules=1)))
def test_the_filter_counts_its_own_packets(card):
    for run in [receive(MIXED, card, vlan=7), receive(MIXED, card, dst_port=5)]:
        summary = run.stop(after=0.9).summary
        assert (summary["rx_pkts"], summary["matched_pkts"]) == (40, 10), run.err
        assert "promiscuous" in run.log
        if "card" not in card:
            assert "takes all packets of the port\n" in run.err
        assert run.err.count("starting again with all packets of the port") == ("no_rules" in card)
        assert run.log[-1] == "cleanup linux_mtu=1500"


@pytest.mark.parametrize("queues", (1, 4))
@pytest.mark.parametrize("options, count, rules", (
    ({"vlan": 7}, 10, ["priority=2 vlan=7 proto=-1"]),
    ({"vlan": 7, "l4": "udp"}, 10, ["priority=2 vlan=7 proto=17"]),
    ({"dst_port": 5}, 10, ["priority=2 vlan=-1 proto=17", "priority=2 vlan=-1 proto=6"]),
    ({"dst_port": 5, "l4": "udp", "src_ip": "10.0.0.1"}, 10, ["priority=2 vlan=-1 proto=17"]),
    ({"dst_port": 5, "src_port": 9, "l4": "udp"}, 0, ["priority=1 vlan=-1 proto=17"]),
    ({"dst_port": 5, "l4": "tcp"}, 0, ["priority=2 vlan=-1 proto=6"]),
    ({"src_ip": "10.0.0.1", "l4": "udp"}, 40, ["priority=3 vlan=-1 proto=17"]),
    ({"src_ip": "10.0.0.1", "l4": "icmp"}, 0, ["priority=3 vlan=-1 proto=1"]),
    ({"dst_ip": "10.0.0.9"}, 0, ["priority=3 vlan=-1 proto=-1"])))
def test_linux_keeps_the_other_packets_of_a_card_that_it_shares(options, count, rules, queues):
    """It took all packets of the port. The devices there lost their sessions,
    and a stream that Scapy counts looked lost."""
    run = receive(MIXED, queues=queues, **options).stop(after=0.6)
    assert run.rc == 0 and "takes only its own packets\n" in run.err
    assert (run.summary["rx_pkts"], run.summary["matched_pkts"]) == (count, count)
    assert [line[5:] for line in run.log if line.startswith("rule ")] == rules
    assert f"for linux={40 - count}" in run.log and "promiscuous" not in run.log
    assert run.log[-1] == "cleanup linux_mtu=1500"


def test_a_card_with_fewer_priorities_takes_the_rule_too():
    run = receive(MIXED, dict(priorities=1), dst_port=5, l4="udp").stop(after=0.6)
    assert run.summary["matched_pkts"] == 10 and "rule priority=0 vlan=-1 proto=17" in run.log, run.err


@pytest.mark.parametrize("card, options", (
    (dict(no_isolate=1), {"dst_port": 5}), (dict(no_rules=1), {"dst_port": 5}), ({}, {})))
def test_it_ends_rather_than_cut_the_server_off(card, options):
    """The server is reached over this card. Nobody could even stop the stream."""
    run = receive(MIXED, card, only_ours=None, **options).end()
    assert run.rc == 1 and "failed: this card gives DPDK all packets or none, and Linux needs it" in run.err
    assert "promiscuous" not in run.log and run.log[-1] == "cleanup linux_mtu=1500"


def test_a_card_that_only_dpdk_has_needs_no_rule():
    run = receive(MIXED, dict(card="bnxt"), only_ours=None, dst_port=5).stop(after=0.6)
    assert run.summary["matched_pkts"] == 10 and not [line for line in run.log if line.startswith("rule ")]


def test_it_says_when_the_port_can_receive():
    """The server starts the sender then. A card gets its link only some time
    after the start, and what is sent before that is not lost by the network."""
    late, ready = receive(FLOWS, dict(link_after=0.7)), receive(FLOWS)
    late.stop(after=1.5), ready.stop(after=1.2)
    launched = "rx_worker[one] launched 1 queue worker(s) on port 0, link="
    assert f"{launched}down\n" in late.err and "\nrx_worker[one] link=up\n" in late.err
    assert f"{launched}up\n" in ready.err and "link=down" not in ready.err
    assert late.summary["rx_pkts"] < ready.summary["rx_pkts"] == 200


def test_a_port_without_a_link_says_so_every_second():
    run = receive(FLOWS, dict(link_after=60)).stop(after=2.3)
    beats = [json.loads(line) for line in run.out.splitlines() if '"ts"' in line]
    assert run.rc == 0 and len(beats) == 2 and {beat["link"] for beat in beats} == {"down"}
    assert beats[1]["ts"] - beats[0]["ts"] == pytest.approx(1, abs=0.4)


@pytest.mark.parametrize("size, vlan, queues, counted", (
    (9000, None, 2, 70), (1600, 7, 2, 70), (1522, 7, 6, 20), (64, None, 6, 20)))
def test_long_frames_get_fewer_queues_when_there_is_little_memory(size, vlan, queues, counted):
    """None of them was counted, and the stream had 100 % loss."""
    run = receive(LONG, dict(memory_mb=300, no_isolate=1), queues=6, frame_size=size,
                  **({"vlan": vlan} if vlan else {})).stop(after=1.2)
    assert configured(run)[0].startswith(f"configure rxq={queues} ")
    assert run.summary["rx_pkts"] == counted, run.err


@pytest.mark.parametrize("memory_mb, queues, size", (
    (300, 1, 16384), (300, 2, 16384), (300, 4, 8192), (300, 8, 4096), (1024, 16, 8192)))
def test_a_stream_of_short_frames_gets_a_queue_that_lasts_longer(memory_mb, queues, size):
    """Linux now and then holds all cores for half a millisecond. At 8 Mpps the
    queue was full by then, and RFC 2544 took that for the limit."""
    run = receive(FLOWS, dict(memory_mb=memory_mb), queues=queues, frame_size=64).stop(after=1.2)
    assert run.rc == 0 and run.summary["rx_pkts"] == 200, run.err
    assert f"rx queue size={size}" in run.log
    assert "frames above" not in run.err


@pytest.mark.parametrize("card, options", (
    ({}, {}), ({}, {"frame_size": 9000}), ({}, {"frame_size": 1519}), (dict(linux_mtu=9000), {})))
def test_the_queue_stays_as_it_is_when_long_frames_may_come(card, options):
    run = receive(LONG, card, **options).stop(after=0.6)
    assert "rx queue size=4096" in run.log and run.summary["rx_pkts"] == 70, run.err


def test_a_long_queue_is_no_longer_than_the_card_allows():
    run = receive(FLOWS, dict(card="intel"), frame_size=64).stop(after=0.6)
    assert run.rc == 0 and run.summary["rx_pkts"] == 200, run.err
    assert [line for line in run.log if line.startswith("rx queue size=")] == ["rx queue size=4096"]


SHARED = "mprq_en=1,rxqs_min_mprq=1,mprq_log_stride_num=8,mprq_log_stride_size=8"


@pytest.mark.parametrize("card, size, rate, shared", (
    (NVIDIA, 64, FAST, True), (NVIDIA, 256, FAST, True), (NVIDIA, 257, FAST, False), (NVIDIA, None, FAST, False),
    (NVIDIA, 128, 90_000_000, False), (NVIDIA, 64, None, False),
    (dict(driver="bnxt_en"), 64, FAST, False), ({}, 64, FAST, False)))
def test_small_packets_share_a_buffer_on_nvidia_cards(card, size, rate, shared):
    """With a buffer for each packet a 400G card took 140 of 230 Mpps. But when
    they share one the card drops some now and then: at 90 Mpps in each of 14
    runs, and in none of 14 with a buffer for each."""
    options = {**({"frame_size": size} if size else {}), **({"rate_pps": rate} if rate else {})}
    run = receive(FLOWS, card, queues=2, **options).stop(after=0.8)
    assert run.rc == 0 and run.summary["rx_pkts"] == 200, run.err
    asked = [line.partition(",")[2] for line in run.log if line.startswith("card ")]
    assert asked == ([SHARED if shared else ""] if card else [])
    assert "starting again" not in run.err


@pytest.mark.parametrize("card, queues, size", (
    (dict(memory_mb=1070), 16, 8192), (dict(memory_mb=1070), 4, 16384), (dict(memory_mb=600), 16, 4096)))
def test_shared_buffers_leave_memory_for_the_sender(card, queues, size):
    run = receive(FLOWS, {**NVIDIA, **card}, queues=queues, frame_size=64, rate_pps=FAST).stop(after=1.5)
    assert run.rc == 0 and run.summary["rx_pkts"] == 200, run.err
    assert f"rx queue size={size}" in run.log and "starting again" not in run.err


@pytest.mark.parametrize("card, queues", (
    (dict(no_sharing=1), 2), (dict(no_sharing=1, linux_mtu=9000), 2), (dict(memory_mb=200), 8)))
def test_it_starts_again_when_the_card_can_not_share_them(card, queues):
    run = receive(FLOWS, {**NVIDIA, **card}, queues=queues, frame_size=64, rate_pps=FAST).stop(after=1.5)
    assert run.rc == 0 and run.summary["rx_pkts"] == 200, run.err
    assert run.err.count("starting again with a buffer for each packet") == 1
    assert f"card {dpdk_workers.PCI}" in run.log                # as it was asked for
    assert run.log[-1] == f"cleanup linux_mtu={card.get('linux_mtu', 1500)}"
