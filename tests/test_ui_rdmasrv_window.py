"""The RDMA windows say what perftest does: a latency test counts messages, the
MTU is that of the port, and a port that is down is told before the start."""
import pytest

pytest.importorskip("PyQt5")
from tests.rdma_window import run_rdma  # noqa: E402

both = pytest.mark.parametrize("window", [
    "blast()", 'topology("A mlx5_0", "B mlx5_0")'], ids=["blast", "topology"])

LATENCY = """
from utils.rdma_report import build_html_report
latency = lambda job: {"final_lat_avg_us": 2.5, "final_lat_p99_us": 3.25, "final_iterations": job.get("iterations")}
def test_type(d, name): d._test_combo.setCurrentIndex(d._test_combo.findData(name))
def go(d):
    n = len(d._run_log); d._start_btn.click(); wait(lambda: len(d._run_log) > n); pump(.1)
def report(d):
    page = build_html_report(title="x", runs=d._run_log[-1:], generated_at="now").split("</style>")[1]
    return " ".join(html.unescape(re.sub("<[^>]+>", " ", page)).split())
def shown(d):
    return [d._length_label.text(), d._duration_spin.isVisibleTo(d), d._messages_spin.isVisibleTo(d), d._msg_size_spin.value()]
"""


@both
def test_a_latency_test_counts_messages(window):
    """A test of 60 seconds sent 10000 messages in a tenth of a second, and
    the report said 60 s."""
    out = run_rdma(LATENCY + f"""
A.result = B.result = latency; d = {window}; d._duration_spin.setValue(60)
test_type(d, "send_lat"); d._messages_spin.setValue(5000); go(d)
say(sent=[[s.get("iterations"), s.get("duration")] for s in starts()], report=report(d), bar=text(d._results_card),
    progress=d._progress_label.text(), params=d._run_log[-1]["params"])
A.asked.clear(); B.asked.clear(); test_type(d, "send_bw"); rate(40.0); go(d)
say(bw=[[s.get("iterations"), s.get("duration")] for s in starts()], bw_report=report(d))
""")
    assert out["sent"] == [[5000, None]] * 2 and out["bw"] == [[None, 60]] * 2
    assert "Messages 5000" in out["report"].replace(",", "") and "Duration" not in out["report"]
    assert "60" not in out["bar"] and "60" not in out["progress"]
    assert "Duration 60 s" in out["bw_report"] and "Messages" not in out["bw_report"]


@both
def test_each_kind_of_test_has_its_own_fields(window):
    """A latency test that was picked by hand kept 64 KiB messages."""
    out = run_rdma(LATENCY + f"""
d = {window}; d._msg_size_spin.setValue(32768); seen = [shown(d)]
for name in ("read_lat", "send_lat", "read_bw", "write_bw", "send_lat"):
    test_type(d, name); seen.append(shown(d))
    if name == "send_lat": d._msg_size_spin.setValue(64)
d._sweep_sizes_check.setChecked(True)
say(seen=seen, free=[d._messages_spin.isEnabled(), d._duration_spin.isEnabled()])
""")
    bw, lat = ["Duration:", True, False], ["Messages:", False, True]
    assert out["seen"] == [bw + [32768], lat + [2], lat + [2], bw + [32768], bw + [32768], lat + [64]]
    assert out["free"] == [False, True]


@both
def test_run_all_after_a_latency_test_uses_large_messages_for_bandwidth(window):
    out = run_rdma(LATENCY + f"""
A.lasts = B.lasts = .02; d = {window}; d._msg_size_spin.setValue(32768); test_type(d, "write_lat")
A.result = B.result = lambda job: latency(job) if job["test"].endswith("_lat") else {{"final_bw_avg_gbps": 40.0}}
d._run_all_check.setChecked(True); d._start_btn.click(); wait(lambda: d._start_btn.isEnabled(), 25)
say(sizes={{s["test"]: s["msg_size"] for s in starts()}}, after=shown(d), chosen=d._test_combo.currentData())
""")
    assert {t: n for t, n in out["sizes"].items() if t.endswith("_bw")} == dict.fromkeys(
        ("send_bw", "write_bw", "read_bw"), 32768)
    assert out["chosen"] == "write_lat" and out["after"] == ["Messages:", False, True, 2]


def test_gid_in_a_line_wins_over_the_field():
    """The field was used for all, so servers whose right index differs could
    not be in one test."""
    out = run_rdma("""
d = topology("A mlx5_0 gid=1, A mlx5_1", "B mlx5_0 gid=0, B mlx5_1", shape="pairwise"); d._gid_index_spin.setValue(3)
d._start_btn.click(); wait(lambda: d._run_log); say(gids=sorted((s["at"], s["device"], s["gid_index"]) for s in starts()))
""")
    assert out["gids"] == [["A", "mlx5_0", 1], ["A", "mlx5_1", 3], ["B", "mlx5_0", 0], ["B", "mlx5_1", 3]]


@both
def test_the_result_says_that_the_port_has_a_smaller_mtu(window):
    """And what else the server did in another way."""
    out = run_rdma(LATENCY + f"""
note = "numactl is not installed"
A.result = B.result = lambda job: {{"final_bw_avg_gbps": 40.0, "final_mtu_bytes": 1024, "warning": note}}
d = {window}; go(d); say(bar=text(d._results_card), report=report(d), tip=d._mtu_combo.toolTip())
A.result = B.result = lambda job: {{"final_bw_avg_gbps": 40.0, "final_mtu_bytes": 4096}}
go(d); say(same=text(d._results_card))
""")
    for place in ("bar", "report"):
        assert "1024 B (asked for 4096 B" in out[place] and "numactl is not installed" in out[place]
    assert "MTU" not in out["same"] and "numactl" not in out["same"]
    assert "smaller" in out["tip"] and "fails" not in out["tip"]


@both
@pytest.mark.parametrize("choice", ["cancel", "continue"])
def test_a_port_that_is_down_on_the_other_server_is_told_before_the_start(window, choice):
    """That was asked for two cards of one server only. With two, the test
    ran into its time limit."""
    out = run_rdma(f"""
B.cards["mlx5_0"]["state"] = "DOWN"; asked = []; d = {window}
def answer(q):
    asked.append(" ".join(text(x) for x in q.findChildren(QLabel))); q._choice = {choice!r}; q.accept()
modal("_StartBlockerConfirmDialog", answer); d._start_btn.click(); wait(lambda: asked); pump(.5)
say(asked=asked, starts=len(starts()), status=text(d._status_label))
""")
    assert "mlx5_0 on client is DOWN" in out["asked"][0]
    assert out["starts"] == (0 if choice == "cancel" else 2)


@both
def test_two_servers_with_ports_that_are_up_are_not_asked(window):
    """Cards of one network are right there, and a card without an address
    can test over its link-local one."""
    out = run_rdma(f"""
A.cards["mlx5_0"]["ip"] = ["198.51.100.1/24"]; B.cards["mlx5_0"]["ip"] = []
d = {window}; d._start_btn.click(); wait(lambda: d._run_log); say(runs=[e["state"] for e in d._run_log])
""")
    assert out["runs"] == ["done"]
