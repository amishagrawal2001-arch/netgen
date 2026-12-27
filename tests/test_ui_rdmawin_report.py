"""The HTML report of RDMA runs: numbers with the right unit, and per cent of
what the line can carry."""
import html
import re

import pytest

from utils.rdma_report import build_html_report
from utils.rdma_perf import _format_rc_error
from utils.rdma_results import add_up, settings_used, summarize, why_failed, worker_row


def report(**run):
    run = {"test": "send_bw", "params": {}, "rows": [], **run}
    return build_html_report(title="t", runs=[run], generated_at="now")


def words(page):
    return " ".join(html.unescape(re.sub(r"<style.*?</style>|<[^>]+>", " ", page, flags=re.S)).split())


def bw(value, **more):
    return {"state": "done", "label": "worker 0", "bw_gbps": value, "msgrate_mpps": 1.0, **more}


def card(side, rate="100 Gb/sec (4X EDR)"):
    return {"side": side, "tg": "TG 0", "hca": "mlx5_0", "ib_port": 1,
            "device": {"name": "mlx5_0", "ports": [{"port": 1, "rate": rate, "state": "ACTIVE"}]}}


def bandwidth(value, **more):
    rows = [bw(value)]
    return report(rows=rows, summary=summarize([rows], "workers"),
                  endpoint_details=[card("server"), card("client")], **more)


def test_the_heads_of_the_result_table_keep_their_unit():
    """All letters large made "(ΜS)" of "(µs)", which reads as milliseconds."""
    page = report(test="send_lat", rows=[{"state": "done", "label": "worker 0", "lat_avg_us": 2.0}])
    style = re.sub(r"/\*.*?\*/", "", "".join(re.findall(r"<style.*?</style>", page, flags=re.S)), flags=re.S)
    heads = [who.strip() for rule, what in re.findall(r"([^{}]+)\{([^{}]*)\}", style)
             if "uppercase" in what for who in rule.split(",") if re.search(r"\bth\b", who)]
    assert all("endpoints" in who for who in heads), heads
    assert "µs" in page


@pytest.mark.parametrize("both, value, share", [(True, 194.0, "97.0%"), (False, 92.0, "92.0%")])
def test_per_cent_of_the_line_rate(both, value, share):
    """perftest adds both directions together: 194 Gbps on a 100 G line is
    97 %, not 194 %."""
    said = words(bandwidth(value, params={"bidirectional": both}))
    assert share in said and ("both directions together" in said) == both


def test_the_slower_side_is_the_line_rate():
    rows = [bw(24.0)]
    said = words(report(rows=rows, summary=summarize([rows], "workers"), endpoint_details=[
        card("server"), card("client", "25 Gb/sec (1X EDR)")]))
    assert "96.0%" in said


def test_a_failed_run_has_its_reason_and_no_number():
    row = worker_row({"returncode": 1, "finished_at": 2, "error": "perftest exited rc=1:\nUnable to accept"},
                     {"returncode": 1, "finished_at": 1, "error": "perftest exited rc=1: \nCouldn't connect to 192.0.2.1"})
    assert (row["side"], row["error"]) == ("client", "Couldn't connect to 192.0.2.1")
    said = words(report(rows=[row], state="failed", error=f"Failed (client side): {row['error']}"))
    assert "Failed (client side): Couldn't connect to 192.0.2.1" in said
    assert "Gbps avg" not in said and "no metric" not in said


def test_nothing_is_guessed_when_perftest_said_nothing():
    said = why_failed({"returncode": 1, "error": "perftest exited rc=1 with no diagnostic output. "
                                                 "Common causes: PFC/ECN mismatch, wrong GID"})
    assert said == "perftest ended without a reason (rc=1)"


def printed(*lines):
    """What perftest prints before a test, and ``lines``."""
    ruler = "-" * 87
    return ["*" * 36, "* Waiting for client to connect... *", "*" * 36, ruler,
            "                    RDMA_Write Bidirectional BW Test",
            " Number of qps   : 1\t\tTransport type : IB", " GID index       : 3", ruler,
            " local address: LID 0000 QPN 0x0109 PSN 0x1b1f4d", ruler,
            " #bytes     #iterations    BW peak[Gb/sec]    BW average[Gb/sec]   MsgRate[Mpps]", *lines]


@pytest.mark.parametrize("rc, lines, said", [
    (-15, [], "perftest was ended on the server (signal 15)"),
    (-9, [" 65536      1000           40.00              39.90              0.076"],
     "perftest was ended on the server (signal 9)"),
    (-15, [" Failed to modify QP 77 to RTR"], "Failed to modify QP 77 to RTR"),
    (1, [], "perftest ended without a reason (rc=1)"),
    (1, [" Port number 1 state is Down", " Couldn't set the link layer"], "Port number 1 state is Down"),
    (1, [" Mtu of the other side is not the same"], "Mtu of the other side is not the same"),
])
def test_what_perftest_prints_in_every_run_is_no_reason(rc, lines, said):
    """The reason was a row of dashes or stars. The text is what the server
    makes of the output."""
    assert why_failed({"returncode": rc, "error": _format_rc_error(rc, printed(*lines))}) == said


@pytest.mark.parametrize("reason", [
    "No answer from 192.0.2.20, port 19000, within 10 seconds. Can this server reach that address?",
    "Timed out: the test did not end within 90 seconds."])
def test_why_netgen_itself_ended_it_is_said(reason):
    """It showed "ended on the server (signal 15)" instead of the first one."""
    assert why_failed({"returncode": -15, "error": reason}) == reason


@pytest.mark.parametrize("p99, worst", [((55.0, 80.0, 10.4), 80.0), ((None, 7.0), 7.0), ((None, None), None)])
def test_the_p99_of_several_workers_is_the_worst(p99, worst):
    """An average of 99th percentiles is not one."""
    rows = [{"state": "done", "lat_avg_us": 5.0, "lat_p99_us": p} for p in p99]
    assert summarize([rows], "workers")["lat_p99_us"] == worst


def test_the_total_has_the_values_of_all_workers():
    """The window had those of the first worker only."""
    rows = [bw(40.0, msgrate_mpps=.25, iters=100), bw(20.0, msgrate_mpps=.5, iters=200)]
    out = summarize([rows], "workers")
    assert (out["bw_avg_gbps"], out["msgrate_avg_mpps"], out["iters_sum"]) == (60.0, .75, 300)
    assert [add_up(rows)[name] for name in ("bw_gbps", "msgrate_mpps", "iters")] == [60.0, .75, 300]
    rows = [{"state": "done", "lat_avg_us": avg, "lat_min_us": low, "lat_max_us": high}
            for avg, low, high in ((2.0, 1.5, 5.0), (4.0, 1.0, 7.0), (9.0, 3.0, 50.0))]
    for out in (summarize([rows], "workers"), add_up(rows)):
        assert (out["lat_avg_us"], out["lat_min_us"], out["lat_max_us"]) == (5.0, 1.0, 50.0)


def test_an_iteration_with_a_failed_pair_does_not_lower_the_average():
    good = [bw(40.0), bw(40.0)]
    out = summarize([good, [bw(40.0), {"state": "failed", "error": "x"}], good], "pairs")
    assert out["bw_avg_gbps"] == 80 and (out["iterations"], out["iterations_attempted"]) == (2, 3)


def test_only_settings_that_perftest_got_are_in_the_report():
    asked = {"duration_s": 30, "qp_count": 4, "msg_size": 2, "bidirectional": False}
    got = settings_used(asked, ["taskset", "-c", "3", "ib_send_lat", "-s", "2", "-n", "10000"])
    assert got == {"ops": 10000, "qp_count": 1, "msg_size": 2, "bidirectional": False}
    got = settings_used(asked, ["ib_send_bw", "-q", "4", "-D", "30", "-s", "2"])
    assert got == asked and settings_used(asked, None) == asked
