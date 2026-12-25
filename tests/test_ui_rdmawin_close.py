"""An RDMA window that is closed leaves nothing on the servers: its tests end,
none starts later, and its test addresses are removed."""
import pytest

pytest.importorskip("PyQt5")
from tests.rdma_window import run_rdma  # noqa: E402

CLOSE = """
def button_close(d): [b for b in d.findChildren(QPushButton) if b.text() == "Close"][0].click()
def esc(d): QTest.keyClick(d, Qt.Key_Escape)
def red(d): d.close()
def give_addresses(d):
    "As the Pre-flight check does: two on one server, one on the other."
    d._preflight_state_ids = {A.url: {"s1", "s2"}, B.url: {"s3"}}
def cleaned():
    return [sorted(x["state_id"] for x in s.did("test_ifaces/cleanup")) for s in (A, B)]
def fresh():
    for s in (A, B):
        s.jobs.clear(); s.asked.clear(); s.hold.clear(); s.lasts = None
"""


def closed(open_window, ways, workers):
    """Close the window in each way and at each moment."""
    return run_rdma(CLOSE + f"""
out = {{}}
for name, how in {ways}.items():
    for moment in ("server half asked", "client half asked", "running", "between iterations"):
        fresh()
        d = {open_window}
        d._parallel_workers_spin.setValue(2); d._iterations_spin.setValue(3)
        give_addresses(d)
        if moment == "server half asked":
            A.hold.add("/api/rdma/perftest/start"); B.hold.add("/api/rdma/perftest/start")
            d._start_btn.click(); ok = wait(lambda: len(starts()) >= 2)
        elif moment == "client half asked":
            B.hold.add("/api/rdma/perftest/start")
            d._start_btn.click(); ok = wait(lambda: B.did("perftest/start"))
        elif moment == "running":
            d._start_btn.click(); ok = wait(lambda: len(running()) == {workers} * 2)
        else:
            A.lasts = B.lasts = .05; type(d).PAUSE_MS = 400
            d._start_btn.click(); ok = wait(lambda: d._iterations and not running())
        jobs = len(starts()); how(d); A.hold.clear(); B.hold.clear()
        pump(.6 if moment == "between iterations" else .25)
        out[name + ", " + moment] = [bool(ok), len(running()), len(starts()) - jobs, cleaned(), d.isVisible(),
                                     len(w._rdma_blast_dialogs if hasattr(w, "_rdma_blast_dialogs") else [])
                                     + len(getattr(w, "_rdma_topology_dialogs", []))]
        type(d).PAUSE_MS = 80
say(out=out, in_window=[x for x in IN_WINDOW if "rdma" in x])
""")


NOTHING_LEFT = [True, 0, 0, [["s1", "s2"], ["s3"]], False, 0]


@pytest.mark.parametrize("window, ways, workers", [
    ("blast()", "dict(button=button_close, esc=esc, red=red)", 2),
    ('topology("A mlx5_0", "B mlx5_0, B mlx5_1")', "dict(esc=esc, red=red)", 4),
], ids=["blast", "topology"])
def test_closing_ends_the_tests_and_removes_the_addresses(window, ways, workers):
    """Close and Esc hid the window only: everything went on, and the next
    iterations were started as well."""
    said = closed(window, ways, workers)
    for case, got in said["out"].items():
        assert got == NOTHING_LEFT, case
    assert len(said["out"]) == 4 * (3 if window == "blast()" else 2)
    assert said["in_window"] == []


@pytest.mark.parametrize("window", ["blast()", 'topology("A mlx5_0", "B mlx5_0")'],
                         ids=["blast", "topology"])
def test_closing_while_the_cards_are_checked_starts_nothing(window):
    said = run_rdma(CLOSE + f"""
fresh(); d = {window}
A.hold.add("/api/rdma/probe"); d._start_btn.click(); pump(.1); esc(d)
A.hold.clear(); pump(.4)
say(starts=len(starts()), open=len(getattr(w, "_rdma_blast_dialogs", []) + getattr(w, "_rdma_topology_dialogs", [])))
""")
    assert said["starts"] == 0 and said["open"] == 0


def test_the_end_of_the_client_ends_the_tests():
    """Qt closes no window when the program ends. The client waits a moment
    for the servers, without a request in the thread of its window."""
    said = run_rdma(CLOSE + """
fresh(); ends = []
QApplication.quit = lambda: ends.append(len(running()))
d = blast(); d._start_btn.click(); wait(lambda: len(running()) == 2); give_addresses(d)
t = topology("A mlx5_1", "B mlx5_1"); t._start_btn.click(); wait(lambda: len(running()) == 4)
from widgets.rdma_preflight_dialog import RdmaPreflightDialog
p = RdmaPreflightDialog([("Server", B.url, "mlx5_0", 1)], parent=w); p.show(); p._state_ids = {B.url: {"p1"}}
A.hold.add("/api/rdma/perftest/stop"); w._is_dirty = False
w._ask_about_unsaved = lambda: True
w.close(); pump(.4); early = list(ends); A.hold.clear(); wait(lambda: ends)
say(early=early, ends=ends, cleaned=cleaned(), in_window=[x for x in IN_WINDOW if "rdma" in x])
""")
    assert said["early"] == [] and said["ends"] == [0]
    assert said["cleaned"] == [["s1", "s2"], ["p1", "s3"]]
    assert said["in_window"] == []


def test_a_server_that_does_not_answer_does_not_keep_the_client_open():
    said = run_rdma(CLOSE + """
fresh(); ends = []
QApplication.quit = lambda: ends.append(1)
d = blast(); d._start_btn.click(); wait(lambda: len(running()) == 2)
A.hold.add("/api/rdma/perftest/stop"); w._ask_about_unsaved = lambda: True
t = time.monotonic(); w.close(); wait(lambda: ends, 12)
say(ends=ends, took=time.monotonic() - t)
""")
    assert said["ends"] == [1] and 3 < said["took"] < 9


def test_stop_ends_the_run_and_what_is_still_being_started():
    said = run_rdma(CLOSE + """
fresh(); d = blast(); d._iterations_spin.setValue(3)
B.hold.add("/api/rdma/perftest/start"); d._start_btn.click(); wait(lambda: B.did("perftest/start"))
d._stop_btn.click(); B.hold.clear(); pump(.4)
say(left=running(), starts=len(starts()), again=d._start_btn.isEnabled(), stop=d._stop_btn.isEnabled())
A.lasts = B.lasts = .05
d._start_btn.click(); wait(lambda: len(d._run_log) == 2); pump(.2)
say(state=[e["state"] for e in d._run_log])
""")
    assert said["left"] == [] and said["starts"] == 2
    assert said["again"] and not said["stop"]
    assert said["state"] == ["stopped", "done"]


@pytest.mark.parametrize("how", ["button_close", "esc", "red"])
def test_a_closed_blast_window_is_forgotten(how):
    """The menu asked about "another Blast window" that was long closed."""
    said = run_rdma(CLOSE + f"""
fresh(); d = blast(); d._start_btn.click(); wait(lambda: len(running()) == 2); {how}(d); pump(.1)
again = blast(); again._start_btn.click(); wait(lambda: len(running()) == 2)
say(open=len(w._rdma_blast_dialogs), boxes=BOXES, runs=len(running()))
""")
    assert said == {**said, "open": 1, "boxes": [], "runs": 2}


def test_a_second_blast_window_on_the_same_card_asks_while_the_first_runs():
    said = run_rdma(CLOSE + """
fresh(); d = blast(); again = blast()
QMessageBox.warning = staticmethod(lambda *a, **k: (BOXES.append(a[1]), QMessageBox.Cancel)[1])
d._start_btn.click(); wait(lambda: len(running()) == 2); again._start_btn.click(); pump(.2)
say(boxes=list(BOXES), runs=len(running())); BOXES.clear()
d._stop_btn.click(); wait(lambda: not running()); again._start_btn.click(); wait(lambda: len(running()) == 2)
say(after=BOXES, last=len(running()))
""")
    assert said["boxes"] == ["Sibling Blast RDMA Flow"] and said["runs"] == 2
    assert said["after"] == [] and said["last"] == 2


def test_the_window_is_ready_for_the_next_start_when_a_run_is_over():
    said = run_rdma("""
d = blast(); d._start_btn.click(); during = [d._start_btn.isEnabled(), d._stop_btn.isEnabled()]
wait(lambda: d._run_log); pump(.1)
stops = len(A.did("perftest/stop")) + len(B.did("perftest/stop")); d.close(); pump(.2)
say(during=during, start=d._start_btn.isEnabled(), stop=d._stop_btn.isEnabled(), status=text(d._status_label),
    progress=d._progress_widget.isVisibleTo(d), late=len(A.did("perftest/stop")) + len(B.did("perftest/stop")) - stops)
""")
    assert said["during"] == [False, True]
    assert said["start"] and not said["stop"] and said["status"] == "Finished."
    assert not said["progress"] and said["late"] == 0


def test_an_address_that_is_set_after_the_end_is_removed_again():
    """The window, or the Pre-flight check, was closed while a server was
    setting the address."""
    out = run_rdma(CLOSE + """
CONFIGURE = "/api/rdma/test_ifaces/configure"
for n, c in enumerate(A.cards.values()): c["ip"] = [f"192.0.2.{10 + n}/24"]; c["gids"] = A.gids(c)
d = blast(A, A); d._client_device_combo.setCurrentIndex(1); A.hold.add(CONFIGURE)
modal("_StartBlockerConfirmDialog", lambda p: p._on_apply()); d._start_btn.click(); wait(lambda: A.did("test_ifaces/configure"))
esc(d); A.hold.clear(); wait(lambda: A.did("test_ifaces/cleanup"), 3); pump(.1); say(window=A.states, starts=len(starts()))
A.asked.clear(); d = blast(A, A); A.hold.add(CONFIGURE)
def apply(p):
    wait(lambda: p._config_rows); p._config_rows[0]["cidr_edit"].setText("10.9.0.1/24"); p._apply_btn.click()
    wait(lambda: A.did("test_ifaces/configure")); p.reject()
modal("RdmaPreflightDialog", apply); d._on_preflight_clicked(); A.hold.clear(); wait(lambda: A.did("test_ifaces/cleanup"), 3); pump(.1)
say(preflight=A.states, set=len(A.did("test_ifaces/configure")))
""")
    assert out["window"] == {} and out["starts"] == 0
    assert out["preflight"] == {} and out["set"] == 1


def test_the_address_of_the_faster_server_is_removed_as_well():
    """One server had set its address, the other not yet, when the Pre-flight
    check was closed."""
    out = run_rdma(CLOSE + """
d = blast(A, B); B.hold.add("/api/rdma/test_ifaces/configure")
def apply(p):
    wait(lambda: len(p._config_rows) == 2)
    for n, row in enumerate(p._config_rows): row["cidr_edit"].setText(f"10.9.0.{n + 1}/24")
    p._apply_btn.click(); wait(lambda: A.states and B.did("test_ifaces/configure")); pump(.3); p.reject()
modal("RdmaPreflightDialog", apply); d._on_preflight_clicked()
B.hold.clear(); esc(d); wait(lambda: not A.states and B.did("test_ifaces/cleanup"), 3); pump(.1)
say(states=[A.states, B.states], set=[len(s.did("test_ifaces/configure")) for s in (A, B)])
""")
    assert out["set"] == [1, 1] and out["states"] == [{}, {}]
