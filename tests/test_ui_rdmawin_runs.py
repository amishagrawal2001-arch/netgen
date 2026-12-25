"""Runs of the RDMA windows: the settings are those of the start, parallel
workers get their CPUs, "Run all tests" goes through all tests, and the check
before the start leaves the choice to the user."""
import pytest

pytest.importorskip("PyQt5")
from tests.rdma_window import run_rdma  # noqa: E402

WINDOWS = {"blast": "blast()", "topology": 'topology("A mlx5_0", "B mlx5_0")'}
both = pytest.mark.parametrize("window", WINDOWS.values(), ids=WINDOWS)

LATENCY = """
latency = lambda job: {"final_lat_avg_us": 2.5, "final_lat_min_us": 2.0, "final_lat_max_us": 9.0, "final_lat_p99_us": 3.25,
                       "final_iterations": 10000}
def test_type(d, name): d._test_combo.setCurrentIndex(d._test_combo.findData(name))
"""


@both
def test_the_report_has_the_settings_of_the_start(window):
    """The fields can be changed while a test runs."""
    out = run_rdma(f"""
A.lasts = B.lasts = .4; A.result = B.result = lambda job: {{"final_bw_avg_gbps": 40.0, "final_iterations": 777}}
d = {window}; d._msg_size_spin.setValue(4096); d._iterations_spin.setValue(2)
d._start_btn.click(); wait(lambda: len(running()) == 2)
d._msg_size_spin.setValue(128); d._parallel_workers_spin.setValue(5); d._iterations_spin.setValue(1)
wait(lambda: d._run_log)
say(params=d._run_log[0]["params"], sent=[s["msg_size"] for s in starts()], rows=d._run_log[0]["rows"])
""")
    assert out["params"]["msg_size"] == 4096 and out["params"]["parallel_workers"] == 1
    assert out["sent"] == [4096] * 4
    assert [r["iters"] for r in out["rows"]] == [777, 777]


@both
def test_a_second_run_has_nothing_of_the_first(window):
    out = run_rdma(LATENCY + f"""
d = {window}; test_type(d, "send_lat"); A.result = B.result = latency
d._start_btn.click(); wait(lambda: d._run_log); pump(.1); d._run_all_check.setChecked(False)
test_type(d, "send_bw"); rate(40.0); A.lasts = B.lasts = .3; d._start_btn.click(); pump(.05); hidden = not d._results_card.isVisibleTo(d)
wait(lambda: len(d._run_log) == 2); pump(.1)
say(hidden=hidden, first=d._run_log[0]["summary"], second=d._run_log[1]["summary"], rows=d._run_log[1]["rows"], bar=text(d._results_card))
""")
    assert out["hidden"]
    assert out["first"]["lat_avg_us"] == 2.5 and out["first"]["lat_p99_us"] == 3.25
    assert "lat_avg_us" not in out["second"] and out["second"]["bw_avg_gbps"] == 40
    assert len(out["rows"]) == 1 and "µs" not in out["bar"]


@both
def test_a_latency_test_shows_microseconds(window):
    out = run_rdma(LATENCY + f"""
A.result = B.result = latency; d = {window}; test_type(d, "read_lat"); d._iterations_spin.setValue(2)
d._start_btn.click(); wait(lambda: d._run_log); pump(.1)
t = getattr(d, "_stats_table", None)
say(bar=text(d._results_card), style=d._results_card.text(), table=t and rows(t), head=t and [t.horizontalHeaderItem(c).text() for c in (4, 5)],
    line=text(d._total_label) if t else d._stats_view.toPlainText())
""")
    assert "2.50 µs" in out["bar"] and "3.25 µs" in out["bar"] and "Gbps" not in out["bar"]
    assert "font-size:18px" in out["style"]
    if out["table"]:
        assert out["head"] == ["Lat avg (µs)", "Lat p99 (µs)"]
        assert [r[4] for r in out["table"][:2]] == ["2.50", "2.50"] and out["table"][0][5] == "3.25"
        assert out["table"][2][0] == "Σ" and out["table"][2][4].startswith("2.50") and "9.00" in out["table"][2][4]
        assert "LAT AVG" in out["line"]
    else:
        assert "avg=2.5µs" in out["line"] and "p99=3.25µs" in out["line"]


def test_a_failed_pair_is_marked_in_the_rows_of_its_own_iteration():
    out = run_rdma("""
d = topology("A mlx5_0", "B mlx5_0, B mlx5_1"); d._iterations_spin.setValue(2)
seen = set()
def result(job):
    seen.add(job["handshake_id"])
    return "Couldn't connect" if len(seen) > 2 and "pair 1" in job["note"] else {"final_bw_avg_gbps": 40.0}
A.result = B.result = result
d._start_btn.click(); wait(lambda: d._run_log); pump(.1); say(rows=[r[:1] + r[3:5] for r in rows(d._stats_table)], bar=text(d._results_card))
""")
    assert out["rows"][:4] == [["0.0", "done", "40.00"], ["0.1", "done", "40.00"],
                               ["1.0", "done", "40.00"], ["1.1", "failed (rc=1)", "—"]]
    assert "1 of 4 pair tests failed. pair 1 in iteration 2" in out["bar"]
    assert "80.00 Gbps" in out["bar"] and "1 of 2 iterations" in out["bar"]


@both
def test_workers_get_the_cpus_near_the_card(window):
    """Max BW asks once; the answer is good for all later starts. No CPU
    number that the server does not have."""
    out = run_rdma(f"""
A.plain["/api/rdma/host_info"] = {{"cpu_count": 6, "hca_numa": {{"mlx5_0": 1}},
    "numa_nodes": [{{"node_id": 0, "cpus": [0, 1]}}, {{"node_id": 1, "cpus": [4, 5, 9]}}]}}
def said(): return text(d._status_label) + (d._stats_view.toPlainText() if hasattr(d, "_stats_view") else "")
def pins(): return [(s["cpu_pin"], s["numa_pin"]) for s in starts() if s["role"] == "server" and "cpu_pin" in s]
A.lasts = B.lasts = .5; d = {window}; d._parallel_workers_spin.setValue(3)
d._start_btn.click(); wait(lambda: len(running()) == 6); pump(.05); say(plain=pins(), why=said()); wait(lambda: d._run_log)
d._max_bw_btn.click(); wait(lambda: A.url in d._host_info_cache); pump(.05); say(picked=said(), workers=d._parallel_workers_spin.value())
for n in (2, 3):
    A.asked.clear(); B.asked.clear(); d._start_btn.click(); wait(lambda: len(running()) == 6); pump(.05); say(**{{f"run{{n}}": pins()}}, there=said()); wait(lambda: len(d._run_log) == n)
""")
    assert sorted(out["plain"]) == [[1, None], [2, None]]
    assert "3 workers · the first on any CPU, the others on cpus=[1-2]" in out["why"] and "Max BW was not used" in out["why"]
    assert out["workers"] == 3 and "[4-5,9]" in out["picked"] and "numa=1" in out["picked"]
    assert sorted(out["run2"]) == sorted(out["run3"]) == [[5, 1], [5, 1]]
    assert "the others on cpus=[5] · numa=1" in out["there"]


def test_a_card_that_is_not_in_the_map_of_the_server_is_told():
    out = run_rdma("""
A.plain["/api/rdma/host_info"] = {"cpu_count": 4, "hca_numa": {}, "numa_nodes": [{"node_id": 0, "cpus": [0, 1, 2, 3]}]}
d = blast(); d._max_bw_btn.click(); wait(lambda: A.url in d._host_info_cache); d._start_btn.click(); wait(lambda: d._run_log)
say(text=d._stats_view.toPlainText())
""")
    assert "mlx5_0 is not in the NUMA map of the server" in out["text"]


def test_the_cpus_of_each_pair_are_told():
    """Which cards run without the CPUs near them?"""
    out = run_rdma("""
A.plain["/api/rdma/host_info"] = {"cpu_count": 6, "hca_numa": {"mlx5_0": 1}, "numa_nodes": [{"node_id": 0, "cpus": [0, 1]}, {"node_id": 1, "cpus": [4, 5]}]}
A.lasts = B.lasts = .4; d = topology("A mlx5_0 label=near, B mlx5_0 label=b0, B mlx5_1 label=b1", "B mlx5_1 label=b1, A mlx5_1 label=a1, A mlx5_0 label=near", shape="pairwise")
d._max_bw_btn.click(); wait(lambda: A.url in d._host_info_cache); d._parallel_workers_spin.setValue(2)
d._start_btn.click(); wait(lambda: len(running()) == 12); pump(.05); say(status=d._status_label.toolTip() or text(d._status_label))
""")
    said = [part.split(": ", 1) for part in out["status"].removeprefix("Running. ").split("; ")]
    assert [cards for cards, _what in said] == ["near", "b1, b0", "a1"]
    assert "cpus=[5] · numa=1" in said[0][1]
    assert "Max BW was not used for this server" in said[1][1]
    assert "mlx5_1 is not in the NUMA map" in said[2][1]


@both
def test_each_side_gets_the_cpus_of_its_own_server(window):
    """The client got those of the server: another NUMA node, or no such CPU."""
    out = run_rdma(f"""
for s, cpus in ((A, [4, 5, 6]), (B, [1, 2, 3])):
    s.plain["/api/rdma/host_info"] = {{"cpu_count": 8, "hca_numa": {{"mlx5_0": 1}}, "numa_nodes": [{{"node_id": 1, "cpus": cpus}}]}}
A.lasts = B.lasts = .3; d = {window}
d._max_bw_btn.click(); wait(lambda: len(d._host_info_cache) == 2); pump(.05); d._start_btn.click(); wait(lambda: d._run_log)
say(workers=d._parallel_workers_spin.value(), pins=[(s["role"], s["cpu_pin"], s["numa_pin"]) for s in starts() if "cpu_pin" in s])
""")
    assert out["workers"] == 3
    assert sorted(out["pins"]) == [["client", 2, 1], ["client", 3, 1], ["server", 5, 1], ["server", 6, 1]]


def test_a_list_of_cpus_is_short():
    from widgets.rdma_run import format_cpus
    assert [format_cpus(x) for x in ([0, 1, 2, 3], [0, 1, 2, 5, 6, 7], [0], [], [15, 1, 0, 2])] == [
        "[0-3]", "[0-2,5-7]", "[0]", "[]", "[0-2,15]"]


def test_run_all_in_the_topology_window():
    """At the end the fields are as the user left them, also the type."""
    out = run_rdma(LATENCY + """
A.lasts = B.lasts = .02
A.result = B.result = lambda job: latency(job) if job["test"].endswith("_lat") else "Couldn't connect" if job["test"] == "write_bw" else {"final_bw_avg_gbps": 40.0}
d = topology("A mlx5_0", "B mlx5_0"); d._parallel_workers_spin.setValue(2); d._msg_size_spin.setValue(8192); d._tx_depth_spin.setValue(99)
test_type(d, "send_lat"); d._sweep_sizes_check.setChecked(True); test_type(d, "send_lat")
said = []; real = d._set_status_neutral
d._set_status_neutral = lambda t: (said.append(t), real(t))
d._run_all_check.setChecked(True); d._start_btn.click(); off = [d._test_combo.isEnabled(), d._run_all_check.isEnabled()]
wait(lambda: d._start_btn.isEnabled(), 25)
say(off=off, on=[d._test_combo.isEnabled(), d._run_all_check.isEnabled()], tests=[e["test"] for e in d._run_log], said=said, states=[e["state"] for e in d._run_log],
    sent={s["test"]: [s["msg_size"], s["tx_depth"], s.get("sweep_sizes", False)] for s in starts()}, runs=len(starts()),
    after=[x.value() for x in (d._msg_size_spin, d._parallel_workers_spin, d._tx_depth_spin)], chosen=d._test_combo.currentData(),
    sweep=d._sweep_sizes_check.isChecked())
""")
    assert out["off"] == [False, False] and out["on"] == [True, True]
    assert len(out["tests"]) == len(set(out["tests"])) == 6
    assert out["states"] == ["done", "failed"] + ["done"] * 4
    assert any(t.startswith("Test 1 of 6 done") for t in out["said"])
    assert any("Next: send_lat, with small messages and one worker" in t for t in out["said"])
    for test, sent in out["sent"].items():
        assert sent == ([2, 2, True] if test.endswith("_lat") else [8192, 99, False]), test
    assert out["runs"] == 2 * (3 * 2 + 3 * 1)
    assert out["after"] == [2, 2, 99] and out["chosen"] == "send_lat" and out["sweep"]


@both
def test_stop_between_two_tests_ends_the_queue(window):
    out = run_rdma(f"""
type_ = rdma_run.RdmaRunWindow; type_.PAUSE_TEST_MS = 400; A.lasts = B.lasts = .02
d = {window}; d._run_all_check.setChecked(True); d._start_btn.click(); wait(lambda: d._run_log); n = len(starts())
d._stop_btn.click(); pump(.6)
say(more=len(starts()) - n, runs=len(d._run_log), start=d._start_btn.isEnabled(), all=d._run_all_check.isEnabled(), status=text(d._status_label))
""")
    assert out["more"] == 0 and out["start"] and out["all"] and out["status"] == "Stopped."
    assert out["runs"] == 1


@both
def test_stop_between_two_iterations_starts_no_other_one(window):
    """What was measured before stays, and is not taken for the whole run."""
    out = run_rdma(f"""
rdma_run.RdmaRunWindow.PAUSE_MS = 400; A.lasts = B.lasts = .02
d = {window}; d._iterations_spin.setValue(3); d._start_btn.click(); wait(lambda: d._iterations and not running()); n = len(starts())
d._stop_btn.click(); pump(.7); say(more=len(starts()) - n, runs=len(d._run_log), start=d._start_btn.isEnabled(), bar=text(d._results_card))
""")
    assert out["more"] == 0 and out["runs"] == 1 and out["start"]
    assert "40.00 Gbps" in out["bar"] and "Stopped after 1 of 3 iterations" in out["bar"]


@both
def test_the_report_is_written_to_a_file(window):
    out = run_rdma(f"""
d = {window}; before = d._export_btn.isEnabled(); d._start_btn.click(); wait(lambda: d._run_log); pump(.1)
QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (TMP + "/r.html", ""))
d._export_btn.click(); say(page=open(TMP + "/r.html").read(), status=text(d._status_label))
""")
    assert "40.00" in out["page"] and "send_bw" in out["page"] and "r.html" in out["status"]


@both
def test_the_progress_has_the_time_and_goes_away(window):
    out = run_rdma(f"""
A.lasts = B.lasts = 1.3; d = {window}; d._duration_spin.setValue(4); d._start_btn.click(); wait(lambda: len(running()) == 2); pump(1.15)
say(during=d._progress_label.text(), bar=d._progress_bar.value(), shown=d._progress_widget.isVisibleTo(d)); wait(lambda: d._run_log); pump(.1)
say(after=d._progress_widget.isVisibleTo(d)); d._start_btn.click(); wait(lambda: d._progress_widget.isVisibleTo(d)); d._stop_btn.click(); pump(.2)
say(stopped=d._progress_widget.isVisibleTo(d))
""")
    assert "1s / 4s" in out["during"] and out["bar"] == 25 and out["shown"]
    assert not out["after"] and not out["stopped"]


def test_two_servers_run_without_an_answer_to_the_check():
    """It says nothing about the test itself, and perftest gives the reason."""
    out = run_rdma("""
real = rdma_run.RdmaRunWindow._later
rdma_run.RdmaRunWindow._later = lambda self, name, ms, what: real(self, name, 300 if name == "probe" else ms, what)
d = blast(); A.hold.add("/api/rdma/probe"); B.wrong["/api/rdma/probe"] = 500, {"error": "no"}
d._start_btn.click(); wait(lambda: d._run_log, 5); say(state=d._run_log[0]["state"], gids=[s["gid_index"] for s in starts()], boxes=BOXES); A.hold.clear()
""")
    assert out["state"] == "done" and out["gids"] == [3, 3] and out["boxes"] == []


@pytest.mark.parametrize("window", ["blast(A, A)", 'topology("A mlx5_0", "A mlx5_1")'], ids=["blast", "topology"])
def test_the_choices_when_two_cards_of_a_server_share_a_network(window):
    """Cancel starts nothing, Continue starts as it is, Pre-flight opens it,
    and after addresses from there nothing is asked again."""
    out = run_rdma("""
for n, c in enumerate(A.cards.values()): c["ip"] = [f"192.0.2.{10 + n}/24"]; c["gids"] = A.gids(c)
d = """ + window + """
if hasattr(d, "_client_device_combo"): d._client_device_combo.setCurrentIndex(1)
asked = []; box = "_StartBlockerConfirmDialog"
def pick(name): return lambda p: (asked.append(name), getattr(p, name)())
modal(box, pick("_on_cancel")); d._start_btn.click(); wait(lambda: asked); pump(.2); say(cancel=len(starts()), idle=d._start_btn.isEnabled())
modal(box, pick("_on_continue")); d._start_btn.click(); wait(lambda: d._run_log); say(go=[s["gid_index"] for s in starts()], added=len(A.did("test_ifaces/configure")))
def apply(p):
    asked.append("preflight"); wait(lambda: p._config_rows); wait(lambda: p._config_rows[1]["cidr_edit"].text()); say(trap=text(p._verdict), free=[r["cidr_edit"].text() for r in p._config_rows], notes=[text(r["note"]) for r in p._config_rows], hint=text(p._status))
    for n, r in enumerate(p._config_rows): r["cidr_edit"].setText(f"10.7{n}.0.1/24")
    p._apply_btn.click(); wait(lambda: p._cleanup_btn.isEnabled()); wait(lambda: "OK" in text(p._verdict)); say(after=text(p._verdict)); p.accept()
modal(box, lambda p: (modal("RdmaPreflightDialog", apply), pick("_on_open_preflight")(p))); d._start_btn.click(); wait(lambda: "preflight" in asked); pump(.3)
A.asked.clear(); n = len(asked); d._start_btn.click(); wait(lambda: len(d._run_log) == 2)
say(again=len(asked) - n, gids=[s["gid_index"] for s in starts()])
""")
    assert out["cancel"] == 0 and out["idle"]
    assert out["go"] == [3, 3] and out["added"] == 0
    assert "Same-subnet" in out["trap"] and out["free"] == ["10.142.0.1/24", "10.143.0.1/24"]
    assert all("has an address in the network of the other card" in n for n in out["notes"]) and out["hint"] == ""
    assert "Pre-flight OK" in out["after"] and "trap" not in out["after"]
    assert out["again"] == 0 and out["gids"] == [5, 5]


def test_a_refused_test_address_is_marked_until_it_is_right():
    out = run_rdma("""
from widgets.rdma_preflight_dialog import RdmaPreflightDialog
real = A.do_test_ifaces_validate
def validate(r):
    bad = [i for i in r.body["ifaces"] if "/" not in i["cidr"]]
    return {"ok": False, "issues": [{"iface": i["name"], "cidr": i["cidr"], "severity": "error", "message": "bad CIDR"} for i in bad]} if bad else real(r)
A.do_test_ifaces_validate = validate
p = RdmaPreflightDialog([("Server", A.url, "mlx5_0", 1)], parent=w); p.show(); wait(lambda: p._config_rows); e = p._config_rows[0]["cidr_edit"]
plain = e.styleSheet(); e.setText("10.9.0.1"); p._apply_btn.click(); wait(lambda: p._apply_btn.isEnabled()); pump(.05)
say(note=text(p._config_rows[0]["note"]), marked=e.styleSheet() != plain, status=text(p._status), set=len(A.did("test_ifaces/configure")))
e.setText("10.9.0.1/24"); p._validate_btn.click(); wait(lambda: p._validate_btn.isEnabled()); pump(.05)
say(cleared=e.styleSheet() == plain, ok=text(p._status))
""")
    assert out["note"] == "bad CIDR" and out["marked"] and "Nothing was set" in out["status"] and out["set"] == 0
    assert out["cleared"] and "can be set" in out["ok"]


def test_apply_and_start_sets_nothing_that_the_server_refuses():
    out = run_rdma("""
for n, c in enumerate(A.cards.values()): c["ip"] = [f"192.0.2.{10 + n}/24"]; c["gids"] = A.gids(c)
A.do_test_ifaces_validate = lambda r: {"ok": False, "issues": [{"iface": "ens1f0np0", "cidr": "", "severity": "error", "message": "is the management port"}]}
d = blast(A, A); d._client_device_combo.setCurrentIndex(1)
modal("_StartBlockerConfirmDialog", lambda p: p._on_apply()); d._start_btn.click(); wait(lambda: d._start_btn.isEnabled()); pump(.1)
say(status=text(d._status_label), set=len(A.did("test_ifaces/configure")), starts=len(starts()))
""")
    assert "is the management port" in out["status"] and "Pre-flight" in out["status"]
    assert out["set"] == 0 and out["starts"] == 0


def test_text_from_a_server_is_no_html():
    from PyQt5.QtWidgets import QApplication, QLabel
    app = QApplication.instance() or QApplication([])   # noqa: F841
    from widgets.rdma_run import show_result
    label = QLabel()
    show_result(label, {"test": "<b>x</b>", "state": "failed", "error": "<img src=x>"}, ["<i>shape</i>"])
    assert "<img" not in label.text() and "<b>x</b>" not in label.text() and "<i>" not in label.text()
