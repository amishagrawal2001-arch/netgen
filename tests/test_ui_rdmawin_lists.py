"""RDMA Devices and RDMA Jobs, and errors of a server in all RDMA windows."""
import pytest

pytest.importorskip("PyQt5")
from tests.rdma_window import run_rdma  # noqa: E402

LISTS = """
def window(title):
    return [x for x in app.topLevelWidgets() if x.windowTitle() == title and x.isVisible()][-1]
def devices(*servers):
    of_client(*(servers or (A,))); w.show_rdma_devices_dialog(); d = window("RDMA Devices"); pump(.3); return d
def jobs(*servers):
    of_client(*(servers or (A,))); w.show_rdma_jobs_dialog(); d = window("RDMA perftest Jobs"); pump(.3); return d
def everything(d):
    return " ".join([text(x) for x in d.findChildren(QLabel) if x.isVisibleTo(d)]
                    + [x.toPlainText() for x in d.findChildren(QTextEdit)]
                    + [c for t in d.findChildren(QTableWidget) for r in rows(t) for c in r])
def job(server, **more):
    n = f"j{len(server.jobs)}"
    server.jobs[n] = dict({"job_id": n, "role": "server", "test": "send_bw", "device": "mlx5_0", "listen_port": 18600,
                           "started_at": time.time(), "t0": time.monotonic(), "running": True, "returncode": None,
                           "finished_at": None}, **more)
"""


def test_the_cards_with_the_index_and_the_type_of_each_gid():
    out = run_rdma(LISTS + """
d = devices(); end = time.monotonic() + 15      # the index comes with a second answer
while "GID index" not in everything(d) and time.monotonic() < end: pump(.1)
say(text=everything(d))""")
    for line in ("0 · RoCE v1 · fe80::1", "1 · RoCE v2 · fe80::1", "3 · RoCE v2 · 192.0.2.10"):
        assert line in out["text"]
    assert "mtu=0B" not in out["text"] and "perftest ?" not in out["text"]
    assert "iface=ens1f0np0" in out["text"] and "perftest is installed" in out["text"]


def test_a_server_that_gives_the_gids_with_their_index_is_not_asked_again():
    """The next server does it in the list of the cards itself."""
    out = run_rdma(LISTS + """
real = A.do_devices
def better(r):
    said = real(r)
    for d in said["devices"]:
        d["ports"][0].update(mtu=4096, gids=[{"index": i, "type": t, "address": a} for i, a, t in A.cards[d["name"]]["gids"]])
    return said
A.do_devices = better; A.asked.clear(); d = devices()
say(text=everything(d), asked=[p for _m, p, _b in A.asked if p.endswith("/probe")])
""")
    assert "3 · RoCE v2 · 192.0.2.10" in out["text"] and "mtu=4096B" in out["text"]
    assert out["asked"] == []


def test_the_jobs_are_a_table_that_says_what_happened():
    out = run_rdma(LISTS + """
A.lasts = None
job(A); job(A, role="client", peer_addr="192.0.2.20", running=False, returncode=0, final_bw_avg_gbps=92.5, started_at=0)
job(A, running=False, returncode=-15, error="perftest exited rc=-15 with no diagnostic. Common causes: PFC/ECN mismatch")
job(A, running=False, returncode=1, error="perftest exited rc=1: hello\\nCouldn't connect to 192.0.2.20")
d = jobs(); t = d._table
say(head=[t.horizontalHeaderItem(c).text() for c in range(t.columnCount())], rows=sorted(rows(t), key=lambda r: r[1]), text=everything(d))
""")
    assert out["head"][1:] == ["State", "Role", "Test", "Card", "Partner", "Port", "Started", "Result"]
    done, failed, runs, stopped = out["rows"]
    assert done[1:7] == ["done", "client", "send_bw", "mlx5_0", "192.0.2.20", "18600"]
    assert done[8] == "92.5 Gbps"
    assert failed[1] == "failed (rc=1)" and failed[8] == "Couldn't connect to 192.0.2.20"
    assert runs[1] == "running" and runs[5] == "-" and runs[8] == "-" and ":" in runs[7]
    assert stopped[1] == "stopped" and stopped[8] == "-"
    assert "None" not in out["text"] and "Common causes" not in out["text"]


def test_a_test_that_nobody_ends_can_be_stopped_after_a_question():
    out = run_rdma(LISTS + """
A.lasts = B.lasts = None; job(A); job(B); job(B, running=False, returncode=0)
answer = []
QMessageBox.question = staticmethod(lambda *a, **k: (BOXES.append(a[2]), answer[0])[1])
d = jobs(A, B); before = d._stop_btn.isEnabled(); d._table.selectAll(); pump(.05)
answer[:] = [QMessageBox.No]; d._stop_btn.click(); pump(.2); say(no=A.did("perftest/stop") + B.did("perftest/stop"))
answer[:] = [QMessageBox.Yes]; d._stop_btn.click(); pump(.4)
say(before=before, yes=[[x["job_id"] for x in s.did("perftest/stop")] for s in (A, B)], ask=BOXES[0], left=running(),
    states=[r[1] for r in rows(d._table)], after=d._stop_btn.isEnabled(), refused=len(BOXES))
""")
    assert out["no"] == [] and out["yes"] == [["j0"], ["j0"]] and out["left"] == []
    assert "someone else" in out["ask"] and "these 2 tests" in out["ask"]
    assert not out["before"] and not out["after"] and out["refused"] == 2
    assert sorted(out["states"]) == ["done", "stopped", "stopped"]


@pytest.mark.parametrize("code, answer, said", [
    (500, {}, "The server answered with an error (500)"),
    (500, {"error": "ibv_devinfo crashed"}, "ibv_devinfo crashed"),
    (403, {}, "Your role on this server does not allow this"),
])
def test_an_error_of_the_server_is_not_taken_for_an_empty_answer(code, answer, said):
    """The windows said "no RDMA devices", "perftest is NOT installed", "no
    perftest jobs" and "failed: None" about a healthy server."""
    out = run_rdma(LISTS + f"""
bad = {(code, answer)!r}
d = blast()                 # its lists are read while the server is well
for path in ("devices", "probe", "perftest/installed", "perftest/jobs", "perftest/start"):
    A.wrong["/api/rdma/" + path] = bad
seen = dict(devices=everything(devices()), jobs=everything(jobs()))
d._start_btn.click(); wait(lambda: d._run_log); pump(.1); seen["start"] = everything(d)
of_client(A); w.show_rdma_blast_flow_dialog(); e = w._rdma_blast_dialogs[-1]; pump(.3); seen["blast"] = everything(e)
t = topology("A mlx5_0", "B mlx5_0"); t._start_btn.click(); wait(lambda: t._run_log); pump(.1); seen["topology"] = everything(t)
from widgets.rdma_topology_dialog import _EndpointPickerDialog
p = _EndpointPickerDialog([(A.url, "TG 0")], parent=w); p.show(); pump(.3); seen["picker"] = everything(p)
from widgets.rdma_preflight_dialog import RdmaPreflightDialog
f = RdmaPreflightDialog([("Server", A.url, "mlx5_0", 1)], parent=w); f.show(); pump(.3); seen["preflight"] = everything(f)
say(seen=seen, card=e._server_device_combo.currentText(), start=e._start_btn.isEnabled())
""")
    for window, text in out["seen"].items():
        assert said in text, window
        for wrong in ("no RDMA devices", "not installed", "NOT installed", "No perftest jobs", "None", "lacks"):
            assert wrong not in text, (window, wrong)
    assert said in out["card"]


def test_an_empty_answer_still_means_none():
    out = run_rdma(LISTS + """
A.cards = {}; A.installed = False
say(devices=everything(devices()), jobs=everything(jobs()))
""")
    assert "no RDMA devices found" in out["devices"]
    assert "not installed" in out["devices"] and "No perftest jobs" in out["jobs"]
