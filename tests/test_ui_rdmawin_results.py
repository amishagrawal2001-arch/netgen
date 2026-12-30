"""What the RDMA windows say about a run: the sum of all workers and pairs, a
failure as a failure, and the same in the bar, the table and the report."""
import pytest

pytest.importorskip("PyQt5")
from tests.rdma_window import run_rdma  # noqa: E402

REPORT = """
from utils.rdma_report import build_html_report
def report(d):
    page = build_html_report(title="t", runs=list(d._run_log), generated_at="now")
    return " ".join(html.unescape(re.sub(r"<style.*?</style>|<[^>]+>", " ", page, flags=re.S)).split())
def go(d, runs=1):
    d._start_btn.click(); assert wait(lambda: len(d._run_log) >= runs, 15); pump(.1)
"""


def test_workers_that_end_after_the_first_one_count():
    """The window looked at the first worker only. When it ended before the
    others, the window stayed "running" for ever."""
    out = run_rdma(REPORT + """
def later(job):
    n = int((re.search("-w(\\\\d)", job["handshake_id"]) or [0, 0])[1])
    return [.05, .1, .4, .9][n]
A.lasts = B.lasts = later
A.result = B.result = lambda job: ("Failed to modify QP" if "-w2" in job["handshake_id"]
                                   else {"final_bw_avg_gbps": 20.0} if "-w" in job["handshake_id"]
                                   else {"final_bw_avg_gbps": 40.0})
d = blast(); d._parallel_workers_spin.setValue(4)
go(d)
say(bar=text(d._results_card), state=d._run_log[0]["state"], start=d._start_btn.isEnabled(), report=report(d))
""")
    assert "80.00 Gbps" in out["bar"] and "3 of 4 workers" in out["bar"]
    assert "Failed to modify QP" in out["bar"] and not out["bar"].startswith("✓")
    assert out["state"] == "partly failed" and out["start"]
    assert "Failed to modify QP" in out["report"]


def test_every_iteration_is_the_sum_of_its_workers():
    out = run_rdma(REPORT + """
d = blast(); d._parallel_workers_spin.setValue(3); d._iterations_spin.setValue(3)
go(d)
e = d._run_log[0]
say(rows=[(r["label"], r["bw_gbps"]) for r in e["rows"]], bar=text(d._results_card), report=report(d))
""")
    assert out["rows"] == [["iter #1", 120.0], ["iter #2", 120.0], ["iter #3", 120.0]]
    assert "120.00 Gbps" in out["bar"]
    assert "total across 3 workers, average across 3 iterations" in out["bar"]
    assert "120.00 Gbps" in out["report"]


def test_workers_without_any_value_do_not_hang_the_window():
    out = run_rdma(REPORT + """
A.result = B.result = lambda job: {}
d = blast(); d._parallel_workers_spin.setValue(2); go(d)
say(bar=text(d._results_card), state=d._run_log[0]["state"])
""")
    assert out["state"] == "failed" and "gave no result" in out["bar"]


def test_a_topology_adds_up_pairs_and_averages_iterations():
    """2 pairs of 40 Gbps are 80, in every place, however often they run."""
    out = run_rdma(REPORT + """
d = topology("A mlx5_0", "B mlx5_0, B mlx5_1"); d._iterations_spin.setValue(3); go(d)
say(bar=text(d._results_card), line=text(d._total_label), report=report(d), rows=table(d._stats_table),
    summary=d._run_log[0]["summary"])
""")
    for place in ("bar", "line", "report"):
        assert "80.00 Gbps" in out[place], place
        assert "240" not in out[place], place
    assert "total across 2 pairs, average across 3 iterations" in out["bar"] and "mesh" in out["bar"]
    assert [r[0] for r in out["rows"]] == ["0.0", "0.1", "1.0", "1.1", "2.0", "2.1", "Σ"]
    assert out["rows"][-1][4].startswith("80.00")
    assert (out["summary"]["bw_min_gbps"], out["summary"]["bw_max_gbps"]) == (80, 80)


@pytest.mark.parametrize("window", ["blast()", 'topology("A mlx5_0", "B mlx5_0")'], ids=["blast", "topology"])
def test_the_spread_of_the_iterations_is_shown(window):
    """That is what one runs several of them for."""
    out = run_rdma(REPORT + f"""
seen = iter([10.0, 60.0, 20.0]); B.result = lambda job: {{"final_bw_avg_gbps": next(seen), "final_msg_rate_mpps": .5}}
d = {window}; d._iterations_spin.setValue(3); go(d)
say(bar=text(d._results_card), report=report(d), last=table(d._stats_table)[-1] if hasattr(d, "_stats_table") else [])
""")
    for place in ("bar", "report"):
        assert "30.00 Gbps" in out[place] and "min 10.00 / max 60.00 Gbps" in out[place], place
    assert not out["last"] or out["last"][4] == "30.00  (min 10.00 / max 60.00)"


def test_the_workers_of_a_pair_run_the_same_test_and_are_stopped_with_it():
    """Extra workers ran with the default settings of the server, nobody
    looked at their result, and Stop all left them running."""
    out = run_rdma(REPORT + """
d = topology("A mlx5_0", "B mlx5_0"); d._parallel_workers_spin.setValue(4)
d._msg_size_spin.setValue(4096); d._qp_count_spin.setValue(3); d._duration_spin.setValue(7); d._tx_depth_spin.setValue(64)
go(d); say(starts=starts(), row=table(d._stats_table)[0], state=d._run_log[0]["state"])
A.result = B.result = lambda job: "Couldn't create QP" if "-w3" in job["handshake_id"] else {"final_bw_avg_gbps": 40.0}
go(d, 2); say(bad=table(d._stats_table)[0], failed=d._run_log[1]["error"], bar=text(d._results_card))
A.lasts = B.lasts = None; d._start_btn.click(); wait(lambda: len(running()) == 8)
n = len(A.did("perftest/stop") + B.did("perftest/stop")); d._stop_btn.click(); wait(lambda: not running())
say(stops=len(A.did("perftest/stop") + B.did("perftest/stop")) - n, left=len(running()), stopped=table(d._stats_table)[0])
""")
    settings = {(s["msg_size"], s["qp_count"], s["duration"], s["mtu"], s["tx_depth"])
                for s in out["starts"]}
    assert settings == {(4096, 3, 7, 5, 64)} and len(out["starts"]) == 8
    assert len({s["handshake_id"] for s in out["starts"]}) == 4
    ports = {s["handshake_id"]: s["listen_port"] for s in out["starts"] if s["role"] == "client"}
    assert len(set(ports.values())) == 4
    assert out["row"][3:5] == ["done", "160.00"] and out["state"] == "done"
    assert out["bad"][3] == "3 of 4 workers" and out["bad"][4] == "120.00"
    assert "Couldn't create QP" in out["failed"] and "Couldn't create QP" in out["bar"]
    assert out["stops"] == 8 and out["left"] == 0 and out["stopped"][3] == "stopped"


@pytest.mark.parametrize("side", ["server", "client"])
@pytest.mark.parametrize("window", ["blast()", 'topology("A mlx5_0", "B mlx5_0")'],
                         ids=["blast", "topology"])
def test_a_failed_test_is_shown_as_failed_with_the_reason(window, side):
    """A tick on green and "(no metric reported)"; the reason was in no place."""
    out = run_rdma(REPORT + f"""
A.result = B.result = lambda job: (
    "perftest exited rc=1:\\nib_send_bw: device mlx5_0\\nCouldn't connect to 192.0.2.10:18515\\nUnable to init"
    if job["role"] == {side!r} else {{}})
A.lasts = B.lasts = lambda job: .05 if job["role"] == {side!r} else None
d = {window}; go(d)
say(bar=text(d._results_card), style=d._results_card.styleSheet(), status=text(d._status_label),
    report=report(d), entry=d._run_log[0], left=running(), lines=d._stats_view.toPlainText() if hasattr(d, "_stats_view") else "")
""")
    why = f"Failed ({side} side): Couldn't connect to 192.0.2.10:18515"
    assert why in out["bar"] and why in out["status"]
    assert "✓" not in out["bar"] and "Gbps" not in out["bar"]
    assert "#fef2f2" in out["style"]
    assert why in out["report"] and "no metric" not in out["report"]
    assert out["entry"]["state"] == "failed" and out["entry"]["rows"][0]["state"] == "failed (rc=1)"
    assert out["left"] == [] and "wrong GID" not in out["lines"]


def test_one_pair_of_two_that_fails_is_told():
    out = run_rdma(REPORT + """
A.result = B.result = lambda job: "Failed to modify QP to RTR" if "pair 1" in job["note"] else {"final_bw_avg_gbps": 40.0}
d = topology("A mlx5_0", "B mlx5_0, B mlx5_1"); go(d)
say(bar=text(d._results_card), rows=table(d._stats_table), report=report(d), status=text(d._status_label))
""")
    assert "1 of 2 pairs failed. pair 1" in out["bar"] and "Failed to modify QP to RTR" in out["bar"]
    assert "total across 1 of 2 pairs" in out["bar"] and not out["bar"].startswith("✓")
    assert [r[3] for r in out["rows"]] == ["done", "failed (rc=1)"]
    assert "1 of 2 pairs failed" in out["report"] and "1 of 2 pairs failed" in out["status"]


def test_a_start_that_the_server_refuses_says_why():
    out = run_rdma(REPORT + """
B.wrong["/api/rdma/perftest/start"] = 400, {"status": "error", "error": "mlx5_0 has no port 1"}
d = blast(); go(d)
say(bar=text(d._results_card), left=running(), start=d._start_btn.isEnabled())
""")
    assert "Failed (client side): mlx5_0 has no port 1" in out["bar"]
    assert out["left"] == [] and out["start"]


@pytest.mark.parametrize("window", ["blast()", 'topology("A mlx5_0", "B mlx5_0")'], ids=["blast", "topology"])
def test_a_test_that_is_ended_from_outside_says_so(window):
    """The reason was a row of dashes: the first line of what perftest prints
    in every run."""
    out = run_rdma(f"""
A.lasts = B.lasts = None; d = {window}; d._start_btn.click(); wait(lambda: len(running()) == 2)
w.show_rdma_jobs_dialog(); j = [x for x in app.topLevelWidgets() if x.windowTitle() == "RDMA perftest Jobs"][0]
wait(lambda: j._table.rowCount() == 2); row = [r for r in range(2) if j._table.item(r, 2).text() == "client"][0]
j._table.selectRow(row); j._stop_btn.click(); wait(lambda: d._run_log); pump(.1)
say(status=text(d._status_label), bar=text(d._results_card), row=d._run_log[0]["rows"][0]["error"])
""")
    why = "perftest was ended on the server (signal 15)"
    assert out["row"] == why and why in out["status"] and why in out["bar"]


def test_a_stopped_run_is_stopped_and_not_failed():
    out = run_rdma(REPORT + """
A.lasts = B.lasts = None; d = blast(); d._start_btn.click(); wait(lambda: len(running()) == 2); pump(.2)
d._stop_btn.click(); pump(.2)
say(entry=d._run_log[0], bar=text(d._results_card), report=report(d))
""")
    assert out["entry"]["state"] == "stopped"
    assert "Stopped" in out["bar"] and "✓" not in out["bar"] and "ailed" not in out["bar"]
    assert "Stopped" in out["report"] and "wrong GID" not in out["report"]


def test_an_answer_that_comes_three_times_counts_once():
    """Each one added a run to the report and a row to the table."""
    out = run_rdma("""
d = topology("A mlx5_0", "B mlx5_0"); d._iterations_spin.setValue(2)
real = d._on_job
def often(worker, side, data, err):
    for _ in range(3): real(worker, side, data, err)
d._on_job = often
d._start_btn.click(); wait(lambda: d._run_log); pump(.5)
say(runs=len(d._run_log), rows=[r[0] for r in table(d._stats_table)], starts=len(starts()), at=d._iteration_idx)
""")
    assert out["runs"] == 1 and out["rows"] == ["0.0", "1.0", "Σ"]
    assert out["starts"] == 4 and out["at"] == 2


def test_a_job_is_not_asked_again_while_an_answer_is_open():
    out = run_rdma("""
A.lasts = B.lasts = None; d = blast(); d._start_btn.click(); wait(lambda: len(running()) == 2); pump(.2)
job = "/api/rdma/perftest/job/" + [j for j in A.jobs][0]
A.hold.add(job); pump(.2); n = sum(p == job for _m, p, _b in A.asked); pump(.6)
say(more=sum(p == job for _m, p, _b in A.asked) - n); A.hold.clear()
""")
    assert out["more"] == 0


def test_run_all_puts_the_fields_back_once():
    """Every later Stop put the old values back, over what was typed since."""
    out = run_rdma("""
A.lasts = B.lasts = .02
d = blast(); spins = (d._msg_size_spin, d._parallel_workers_spin, d._tx_depth_spin)
def now(): return [s.value() for s in spins]
d._msg_size_spin.setValue(32768); d._parallel_workers_spin.setValue(2); d._tx_depth_spin.setValue(77); before = now()
A.result = B.result = lambda job: {"final_lat_avg_us": 2.0, "final_lat_p99_us": 3.0} if job["test"].endswith("_lat") else {"final_bw_avg_gbps": 40.0}
d._run_all_check.setChecked(True); d._start_btn.click(); wait(lambda: d._start_btn.isEnabled(), 25)
sent = {s["test"]: (s["msg_size"], s["tx_depth"]) for s in starts()}
say(before=before, after=now(), tests=[e["test"] for e in d._run_log], sent=sent, combo=d._test_combo.isEnabled())
d._run_all_check.setChecked(False); d._msg_size_spin.setValue(4096)
A.lasts = B.lasts = None; d._start_btn.click(); wait(lambda: len(running()) == 4); d._stop_btn.click(); pump(.1)
say(typed=d._msg_size_spin.value())
d._run_all_check.setChecked(True); d._msg_size_spin.setValue(8192); d._start_btn.click(); wait(lambda: running())
d._stop_btn.click(); pump(.2); say(stopped=now(), left=running())
""")
    assert out["after"] == out["before"] == [32768, 2, 77]
    assert len(out["tests"]) == len(set(out["tests"])) == 6 and out["combo"]
    assert out["sent"]["send_lat"] == [2, 2] and out["sent"]["read_bw"] == [32768, 77]
    assert out["typed"] == 4096
    assert out["stopped"] == [8192, 2, 77] and out["left"] == []


def test_a_new_line_every_two_seconds_is_one_line_that_counts():
    out = run_rdma("""
A.lasts = B.lasts = .8; d = blast(); d._start_btn.click(); wait(lambda: d._run_log)
lines = d._stats_view.toPlainText().splitlines()
say(running=[x for x in lines if "unning" in x], all=lines)
""")
    assert len(out["running"]) <= 1, out["all"]
    assert any("40 Gbps" in line for line in out["all"])


def test_both_directions_and_the_worst_p99_in_the_bar():
    out = run_rdma(REPORT + """
d = blast(); d._bidir_check.setChecked(True); rate(194.0); go(d); say(bw=text(d._results_card), bw_report=report(d))
d._bidir_check.setChecked(False); d._parallel_workers_spin.setValue(3)
d._test_combo.setCurrentIndex(d._test_combo.findData("send_lat"))
P99 = {"": 55.0, "1": 80.0, "2": 10.4}
A.result = B.result = lambda job: {"final_lat_avg_us": 5.0, "final_lat_min_us": 4.0, "final_lat_max_us": 90.0,
    "final_lat_p99_us": P99[(re.search("-w(.)", job["handshake_id"]) or ["", ""])[1]]}
go(d, 2); say(lat=text(d._results_card)); d._run_log = d._run_log[1:]; say(lat_report=report(d))
""", before="""
def do_start(self, r, real=Rdma.do_perftest_start):
    said = real(self, r)
    if r.body.get("bidirectional"): said["cmd"].append("-b"); self.jobs[said["job_id"]]["cmd"] = said["cmd"]
    return said
Rdma.do_perftest_start = do_start
""")
    for place in ("bw", "bw_report"):
        assert "97.0%" in out[place] and "both directions together" in out[place], place
    for place in ("lat", "lat_report"):
        assert "80.00" in out[place] and "48.47" not in out[place], place
        assert "worst of 3 workers" in out[place], place


def test_a_sweep_says_which_size_its_number_is_for():
    """The bar showed the latency of the 8 MiB messages as if it were the
    latency: 178.59 µs, where a small message takes 4.12 µs."""
    out = run_rdma(REPORT + """
ONE = lambda size, us: {"bytes": size, "iters": 1000, "lat_min_us": us, "lat_max_us": us,
                        "lat_typ_us": us, "lat_avg_us": us, "lat_stdev_us": 0.0,
                        "lat_p99_us": us, "lat_p999_us": us}
A.result = B.result = lambda job: {"final_lat_avg_us": 178.59, "final_lat_p99_us": 178.65,
    "final_lat_sweep": [ONE(2, 4.12), ONE(65536, 6.68), ONE(8388608, 178.59)]}
d = blast(); d._test_combo.setCurrentIndex(d._test_combo.findData("write_lat")); pump(.1)
d._sweep_sizes_check.setChecked(True); go(d)
sweep = text(d._results_card), report(d)
A.result = B.result = lambda job: {"final_lat_avg_us": 4.12, "final_lat_p99_us": 4.2}
d._sweep_sizes_check.setChecked(False); go(d, 2)
say(bar=sweep[0], report=sweep[1], single=text(d._results_card))
""")
    for said in (out["bar"], out["report"]):
        assert "178.59 µs avg" in said and "with 8 MiB messages (2 B: 4.12 µs)" in said
    assert "Export report… has every size" in out["bar"]
    assert "4.12 µs avg" in out["single"] and "messages" not in out["single"]


def test_a_sweep_of_several_workers_has_no_curve_but_says_the_size():
    from utils.rdma_report import headline
    run = {"params": {"sweep_sizes": True}, "summary": {"lat_avg_us": 180.0},
           "rows": [{"lat_avg_us": 180.0, "lat_p99_us": 181.0}]}
    assert headline(run)["tail"][0] == "with the largest messages"
    assert headline({**run, "params": {}})["tail"][0] != "with the largest messages"
