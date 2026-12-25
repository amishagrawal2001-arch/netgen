"""Test addresses that are there already, that can't be set or removed, or that
two servers can't reach each other over: what the RDMA windows do and say."""
import pytest

pytest.importorskip("PyQt5")
from tests.rdma_window import run_rdma  # noqa: E402

BEGIN = """
from widgets.rdma_preflight_dialog import RdmaPreflightDialog
def give(server, card, *addresses):
    c = server.cards[card]; c["ip"] = list(addresses); c["gids"] = server.gids(c)
def one_subnet():
    "Both cards of A in one network, as before Apply & Start."
    give(A, "mlx5_0", "192.0.2.10/24"); give(A, "mlx5_1", "192.0.2.11/24")
def apply(p): p._on_apply()
def start(d, runs=1):
    modal("_StartBlockerConfirmDialog", apply); d._start_btn.click()
    wait(lambda: len(d._run_log) >= runs or d._start_btn.isEnabled()); pump(.1)
def one_server():
    d = blast(A, A); d._client_device_combo.setCurrentIndex(1)
    wait(lambda: d._card("client") in d._probes); return d
def set_by(server):
    return [(i["name"], i["cidr"]) for x in server.did("test_ifaces/configure") for i in x["ifaces"]]
def over():
    "The address that each half of a test uses."
    return [(s["role"], s["device"], next(g[1].replace("::ffff:", "") for g in {"A": A, "B": B}[s["at"]].cards[s["device"]]["gids"]
             if int(g[0]) == s["gid_index"])) for s in starts()]
def shown(p):
    wait(lambda: "Checking" not in text(p._verdict)); pump(.2); return text(p._verdict)
def press(p, name):
    getattr(p, name).click(); wait(lambda: p._validate_btn.isEnabled()); pump(.6)
"""


def test_addresses_that_are_there_already_do_not_stop_apply_and_start():
    """The user kept them, or a client ended without removing them. The server
    said "File exists", at every try. They stay: this window did not set them."""
    out = run_rdma(BEGIN + """
one_subnet(); d = one_server()
def keep(p):
    wait(lambda: p._config_rows)
    for r, cidr in zip(p._config_rows, ("10.42.0.1/24", "10.43.0.1/24")): r["cidr_edit"].setText(cidr)
    p._keep_check.setChecked(True); press(p, "_apply_btn"); p.accept()
modal("RdmaPreflightDialog", keep); d._on_preflight_clicked(); d.close(); pump(.1); A.asked.clear()
d = one_server(); start(d)
say(state=d._run_log and d._run_log[0]["state"], status=text(d._status_label), set=set_by(A), over=over())
d.close(); wait(lambda: A.did("test_ifaces/cleanup")); pump(.1); say(left=[c["ip"] for c in A.cards.values()])
""")
    assert out["state"] == "done", out["status"]
    assert out["set"] == [["ens1f0np0", "10.142.0.1/24"], ["ens1f1np1", "10.143.0.1/24"]]
    assert out["over"] == [["server", "mlx5_0", "10.142.0.1"], ["client", "mlx5_1", "10.143.0.1"]]
    assert out["left"] == [["192.0.2.10/24", "10.42.0.1/24"], ["192.0.2.11/24", "10.43.0.1/24"]]


@pytest.mark.parametrize("works", [True, False])
def test_a_server_that_can_not_switch_rp_filter_off_can_test_all_the_same(works):
    """In a container, /proc/sys can be read-only. The addresses were set, and
    the window said to set other ones. A test that fails says it as well."""
    out = run_rdma(BEGIN + f"""
one_subnet(); A.no_sysctl = True; d = one_server()
if not {works}: A.result = lambda job: "Failed to modify QP to RTR"
start(d); say(runs=len(d._run_log), status=text(d._status_label), whole=d._status_label.toolTip(), kind=d._status_label._tint[0])
def again(p): press(p, "_apply_btn"); say(preflight=text(p._status), its_kind=p._status._tint[0]); p.accept()
d._stop_btn.click(); d.close(); pump(.2); give(A, "mlx5_0"); give(A, "mlx5_1"); d = one_server()
modal("RdmaPreflightDialog", lambda p: (wait(lambda: p._config_rows and p._config_rows[1]["cidr_edit"].text()), again(p))); d._on_preflight_clicked()
A.no_sysctl = False; d._start_btn.click(); wait(lambda: d._run_log); pump(.1); say(later=text(d._status_label))
""")
    assert out["runs"] == 1
    assert ("Finished. http" if works else "side): Failed to modify QP to RTR. http") in out["status"]
    assert "could not switch rp_filter off" in out["status"] and "Read-only file system" in out["whole"] + out["status"]
    assert out["kind"] == ("warn" if works else "bad")
    assert "Read-only file system" in out["preflight"] and "2 test address(es) set" in out["preflight"]
    assert out["its_kind"] == "warn" and "rp_filter" not in out["later"]


def test_an_address_that_is_not_set_still_stops_the_start():
    out = run_rdma(BEGIN + """
one_subnet()
A.wrong["/api/rdma/test_ifaces/configure"] = 200, {"ok": True, "state_id": "s", "applied": [], "errors": [
    {"iface": "ens1f0np0", "cidr": "10.42.0.1/24", "message": "Cannot find device"}]}
d = one_server(); start(d); say(starts=len(starts()), status=text(d._status_label))
""")
    assert out["starts"] == 0 and "ens1f0np0: Cannot find device" in out["status"]


@pytest.mark.parametrize("change, said", [
    ('lines = "A mlx5_9"', "there is no RDMA card mlx5_9 on this server"),
    ('lines = "A mlx5_1"; A.cards["mlx5_1"].update(iface=None, ip=[])', "mlx5_1 has no network interface"),
], ids=["mistyped", "no interface"])
def test_a_card_that_can_not_have_an_address_is_named(change, said):
    """"None on server has no IP address", and then that all networks are in
    use: the server was asked about each of them."""
    out = run_rdma(BEGIN + f"""
{change}; d = topology(lines, lines); seen = []
def look(p): seen.append([p.windowTitle(), " ".join(text(x) for x in p.findChildren(QLabel)), [b.text() for b in p.findChildren(QPushButton)]]); p._on_cancel()
modal("_StartBlockerConfirmDialog", look); d._start_btn.click(); wait(lambda: seen); pump(.1)
modal("RdmaPreflightDialog", lambda p: (say(preflight=shown(p)), p.accept())); d._on_preflight_clicked()
say(seen=seen[0], asked=len(A.did("test_ifaces/validate")))
""")
    title, words, buttons = out["seen"]
    assert title == "Card can't be used" and said in words and "None" not in words
    assert "Apply && Start" not in buttons and "Continue anyway" in buttons
    assert said in out["preflight"] and "Check the cable" not in out["preflight"]
    assert "IP missing" not in out["preflight"] and out["asked"] == 0


def test_an_error_of_the_check_is_no_network_in_use():
    out = run_rdma(BEGIN + """
one_subnet(); d = one_server(); wait(lambda: d._card("server") in d._probes)
A.do_test_ifaces_validate = lambda r: {"ok": False, "issues": [{"iface": i["name"], "cidr": i["cidr"], "severity": "error",
    "message": "iface not present"} for i in r.body["ifaces"]]}
start(d); say(status=text(d._status_label), asked=len(A.did("test_ifaces/validate")))
""")
    assert "10.42.0.1/24: iface not present" in out["status"] and "No free network" not in out["status"]
    assert out["asked"] == 1
