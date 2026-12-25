"""Tools > DPDK > Blast a Flow: what it sends is what its fields say, it tells
how the flow is, and it asks before a flow that can do harm."""
import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402

BEFORE = """
SERVERS.append(Server())
A, B = SERVERS[0].answers, SERVERS[1].answers
RUNS = {}               # the flows that run, on both servers

def start(r):
    rows = []
    for card, streams in r.body["streams"].items():
        for s in streams:
            RUNS[s["stream_id"]] = {
                "stream_id": s["stream_id"], "stream_name": s["stream_name"],
                "interface": card, "status": "Running", "tx_count": 5000,
                "tx_rate": 400000.0, "frame_size": 1500, "dpdk_enable": True}
            rows.append({"interface": card, "stream_id": s["stream_id"],
                         "stream_name": s["stream_name"], "status": "started"})
    return {"message": "Traffic started", "started_streams": rows}

def stop(r):
    ids = [s["stream_id"] for s in r.body["streams"]]
    return {"stopped": [{"stream_id": i} for i in ids if RUNS.pop(i, None)],
            "not_found": [i for i in ids if i not in RUNS]}

CARD = {"name": "ens1f0np0", "driver": "mlx5_core", "vendor": "NVIDIA/Mellanox",
        "pci": "0000:18:00.0", "status": "kernel-bound"}
for answers in (A, B):
    answers.update({
        "/api/dpdk/status": {
            "dpdk_installed": True, "tx_worker_exists": True,
            "hugepages_configured": True, "iommu_enabled": True,
            "vfio_loaded": True, "vfio_pci_loaded": True},
        "/api/dpdk/interfaces": {"interfaces": [CARD]},
        "/api/admin/bind_history": {"history": {}},
        "/api/traffic/start": start, "/api/traffic/stop": stop,
        "/api/streams/stats": lambda r: {"active_streams": list(RUNS.values())}})
ARGS = {}
with open(os.path.join(TMP, "session.json"), "w") as f:
    json.dump({"servers": [
        {"tg_id": n, "address": s.url, "selected_interfaces": []}
        for n, s in enumerate(SERVERS)], "streams": {}, "devices": {}}, f)
"""
START = """
from widgets.dpdk_blast_flow_dialog import DpdkBlastFlowDialog
wait(lambda: w.server_tree.topLevelItemCount() == 2
     and all(w.server_tree.topLevelItem(i).childCount() for i in (0, 1)))
ASKED, CLICKS = [], []
def answer(box):
    '''Click the next of CLICKS, else the default as Return does.'''
    ASKED.append([box.text(), box.informativeText(), box.defaultButton().text()])
    name = CLICKS.pop(0) if CLICKS else box.defaultButton().text()
    next(b for b in box.buttons() if b.text().replace("&", "") == name).click()
QMessageBox.exec_ = answer

def sent(path, server=0):
    return [a[2] for a in SERVERS[server].asked
            if a[0] == "POST" and a[1] == path]

def select(server, port=None):
    item = w.server_tree.topLevelItem(server)
    if port:
        item = next(item.child(i) for i in range(item.childCount())
                    if item.child(i).text(0) == port)
    w.server_tree.clearSelection()
    item.setSelected(True); w.server_tree.setCurrentItem(item)

def blast(server=0, card="ens1f0np0"):
    '''A Blast window of this server that is ready to start on the card.'''
    select(server); w.show_dpdk_blast_flow_dialog()
    d = w._blast_dialogs[-1]
    wait(lambda: "already ready" in d._detail.toPlainText())
    d.begin = lambda: d._on_dpdk_ready(card)
    return d

def text(d):
    return d._detail.toPlainText()

def button(d, name):
    return wait(lambda: d._run_btn.isEnabled() and d._run_btn.text() == name)
"""


def client(code, before="", timeout=60):
    return run_client(START + code, before=BEFORE + before, timeout=timeout)


def test_the_flow_has_the_rate_the_cores_and_a_name_of_its_own():
    out = client("""
first, second = blast(), blast(1, "enp160s0f0np0")
first._rate_pps.setValue(1000000); first._tx_cores.setValue(3)
first.begin(); second.begin()
wait(lambda: sent("/api/traffic/start") and sent("/api/traffic/start", 1))
wait(lambda: "wanted" in first._stats_label.text())
say(streams=[s for n in (0, 1) for body in sent("/api/traffic/start", n)
             for rows in body["streams"].values() for s in rows],
    label=first._stats_label.text(), other=second._stats_label.text())
""")
    limited, full = out["streams"]
    from utils.dpdk_tx_worker import _resolve_target_pps, _resolve_tx_cores
    assert _resolve_target_pps(limited) == 1000000
    assert _resolve_target_pps(full) == 0
    assert _resolve_tx_cores(limited) == 3
    assert "dpdk_tx_cores" not in full          # the server chooses
    assert limited["name"].startswith("blast-flow-ens1f0np0-")
    assert limited["name"] == limited["stream_name"]
    # What was asked for stands beside what is sent.
    assert "400 Kpps of 1 Mpps wanted" in out["label"]
    assert "wanted" not in out["other"]


def test_two_flows_on_one_card_have_two_names():
    out = client("""
CLICKS += ["Start Anyway"]
one, two = blast(), blast()
one.begin(); button(one, "Stop Flow")
two.begin(); button(two, "Stop Flow")
say(names=[r["stream_name"] for r in RUNS.values()], asked=ASKED)
""")
    assert len(set(out["names"])) == 2
    assert len(out["asked"]) == 1 and "ens1f0np0" in out["asked"][0][0]


def test_the_warning_for_a_card_in_use_goes_by_server_and_card():
    out = client("""
one, other, same = blast(0), blast(1), blast(0)
one.begin(); button(one, "Stop Flow")
other.begin(); say(other=button(other, "Stop Flow"), first=list(ASKED))
same.begin()
say(second=list(ASKED), started=len(sent("/api/traffic/start")),
    again=same._run_btn.isEnabled())
one._run_btn.click(); button(one, "Start Flow Again"); ASKED.clear()
same.begin(); say(after=button(same, "Stop Flow"), third=ASKED)
""")
    assert out["other"] and out["first"] == []
    (text, _more, default), = out["second"]
    assert "ens1f0np0" in text and default == "Cancel"
    assert out["started"] == 1 and out["again"]
    assert out["after"] and out["third"] == []      # that flow has ended


def test_a_card_can_be_chosen_again_after_no():
    """From the list of cards on: this one keeps the server reachable."""
    out = client("""
from PyQt5.QtWidgets import QDialog, QComboBox
rows = []
def pick(dialog):
    combo = dialog.findChild(QComboBox)
    rows.append([combo.itemText(i) for i in range(combo.count())])
    return QDialog.Accepted
QDialog.exec_ = pick
d = blast()
d._run_btn.click(); wait(lambda: ASKED); pump(.3)
say(no=text(d), sent=len(sent("/api/traffic/start")), button=d._run_btn.text())
CLICKS.append("Send Anyway"); d._run_btn.click()
say(runs=button(d, "Stop Flow"), asked=ASKED)
d._run_btn.click(); button(d, "Start Flow Again")
d._run_btn.click(); say(again=button(d, "Stop Flow"), questions=len(ASKED), rows=rows)
""", """
CARD["management"] = True
""")
    assert "MGMT" in out["rows"][0][0]
    (text, more, default), _again = out["asked"]
    assert default == "Cancel"
    assert "ens1f0np0 keeps the server reachable" in text and "cut you" in more
    assert out["sent"] == 0 and "Nothing was started" in out["no"]
    assert out["button"] == "Choose a card and start…"
    assert out["runs"] and out["again"]
    assert out["questions"] == 2    # not once more for each start


@pytest.mark.parametrize("field, wrong, says", [
    ("_src_ip", "10.0.0.300", "Src IP: “10.0.0.300” is not an IPv4 address"),
    ("_dst_ip", "2001:db8::1", "Dst IP: “2001:db8::1” is not an IPv4 address"),
    ("_dst_mac", "02:00:00:00:00", "Dst MAC: “02:00:00:00:00” is not a MAC"),
])
def test_a_wrong_address_starts_nothing(field, wrong, says):
    out = client(f"""
d = blast()
field = d.{field}
field.setText({wrong!r})
d._run_btn.click(); say(before=text(d))
d.begin(); pump(.3)
say(text=text(d), sent=len(sent("/api/traffic/start")),
    button=[d._run_btn.isEnabled(), d._run_btn.text()],
    marked=field.palette().text().color().name() != d._src_mac.palette().text().color().name())
field.clear(); d._run_btn.click()
say(runs=wait(lambda: "✓" in text(d)), shown=field.text(), after=text(d))
""")
    assert says in out["before"] and says in out["text"]
    assert out["sent"] == 0 and out["marked"]
    assert out["button"] == [True, "Start Flow"]
    # An empty field shows the default that is sent instead.
    assert out["runs"] and out["shown"] in out["after"] + "02:00:00:00:00:02"
    assert out["shown"]


@pytest.mark.parametrize("server", [
    # An error in the answer 200.
    """A["/api/traffic/start"] = lambda r: {"message": "Traffic started",
        "started_streams": [dict(next(iter(start(r)["started_streams"])),
                                 error="no free hugepages")]}""",
    # The start was accepted, and nothing came of it.
    """A["/api/traffic/start"] = lambda r: (start(r), RUNS.clear())[0]""",
    # It is not even in the answer.
    """A["/api/traffic/start"] = {"message": "x", "started_streams": []}""",
    # The sender ended after some seconds, and the server still lists it.
    """def soon(r):
        RUNS and time.monotonic() > BORN + 3 and next(iter(RUNS.values())).update(status="Stopped")
        return {"active_streams": list(RUNS.values())}
def first(r):
    global BORN
    BORN = time.monotonic()
    return start(r)
A["/api/traffic/start"], A["/api/streams/stats"] = first, soon""",
    # The same, and the server does not list it any more.
    """def soon(r):
        time.monotonic() > BORN + 3 and RUNS.clear()
        return {"active_streams": list(RUNS.values())}
def first(r):
    global BORN
    BORN = time.monotonic()
    return start(r)
A["/api/traffic/start"], A["/api/streams/stats"] = first, soon""",
])
def test_a_flow_that_does_not_run_is_not_called_running(server):
    out = client("""
d = blast(); d.begin()
say(over=wait(lambda: d._run_btn.text() == "Start Flow Again", 14), text=text(d),
    enabled=d._run_btn.isEnabled(), known=d.running_flow())
A["/api/traffic/start"], BORN = start, time.monotonic() + 60
d._run_btn.click(); say(again=button(d, "Stop Flow"))
""", server)
    assert out["over"] and out["enabled"] and out["known"] is None
    assert "✓" not in out["text"]
    assert ("has ended" in out["text"] or "did not start" in out["text"])
    assert out["again"]


def test_it_says_when_the_server_does_not_answer():
    out = client("""
d = blast(); d.begin(); wait(lambda: "✓" in text(d))
A["/api/streams/stats"] = (500, {"error": "busy"})
wait(lambda: "✓" not in text(d), 12); say(text=text(d), button=d._run_btn.text())
A["/api/streams/stats"] = lambda r: {"active_streams": list(RUNS.values())}
say(back=wait(lambda: "✓" in text(d)))
""")
    assert "does not answer" in out["text"] and "may still run" in out["text"]
    assert out["button"] == "Stop Flow" and out["back"]


def test_unbind_goes_to_the_server_of_the_window():
    out = client("""
d = blast(0); select(1)
for server in SERVERS: server.asked.clear()
titles = []
real = w._create_interface_selection_dialog
def choose(cards, title, server=""):
    dialog = real(cards, title, server)
    titles.append(dialog.windowTitle())
    dialog.exec = lambda: QDialog.Accepted
    dialog.selected_interface = cards[0]
    return dialog
w._create_interface_selection_dialog = choose
d._unbind_btn.click()
wait(lambda: sent("/api/dpdk/unbind") or sent("/api/dpdk/unbind", 1))
say(first=len(sent("/api/dpdk/unbind")), second=len(sent("/api/dpdk/unbind", 1)),
    titles=titles, host=SERVERS[0].url.split("//")[1], question=BOXES[0][2])
""", """
bound = {"interfaces": [dict(CARD, driver="vfio-pci", vendor="Intel",
                             name="0000:18:00.0 (no interface)",
                             former_name="ens3f0", status="dpdk-bound")]}
for answers in (A, B):
    answers.update({"/api/dpdk/interfaces": bound,
                    "/api/dpdk/unbind": {"success": True}})
""")
    assert (out["first"], out["second"]) == (1, 0)
    assert out["host"] in out["titles"][0]
    assert "Unbind ens3f0 from DPDK" in out["question"]
    assert "auto" not in out["question"] and "\n" in out["question"]


def test_a_card_that_dpdk_has_is_sent_by_its_linux_name():
    """It is listed as "ens3f0 (DPDK)", which no server knows."""
    out = client("""
from PyQt5.QtWidgets import QDialog, QComboBox
rows = []
def pick(dialog):
    combo = dialog.findChild(QComboBox)
    rows.extend(combo.itemText(i) for i in range(combo.count()))
    return QDialog.Accepted
QDialog.exec_ = pick
d = blast(); d._run_btn.click(); button(d, "Stop Flow")
say(cards=list(sent("/api/traffic/start")[0]["streams"]), rows=rows, asked=ASKED,
    binds=len(sent("/api/dpdk/bind")))
d._run_btn.click(); button(d, "Start Flow Again"); say(text=text(d))
""", """
A["/api/dpdk/interfaces"] = {"interfaces": [
    {"name": "0000:5e:00.0 (no interface)", "former_name": "ens3f0",
     "driver": "vfio-pci", "vendor": "Intel", "pci": "0000:5e:00.0",
     "status": "dpdk-bound"}]}
""")
    assert out["cards"] == ["ens3f0"] and "ens3f0 (DPDK)" in out["rows"][0]
    assert out["asked"] == [] and out["binds"] == 0
    # It stays bound when the flow has ended; the way back is told.
    assert "ens3f0 stays bound to DPDK" in out["text"]
    assert "Unbind NIC" in out["text"]


def test_the_numbers_are_told_in_short_units():
    from widgets.dpdk_blast_flow_dialog import _pps
    assert [_pps(n) for n in (0, 999, 1500, 8127000, 2.5e9)] == [
        "0 pps", "999 pps", "1.5 Kpps", "8.13 Mpps", "2.5 Gpps"]
