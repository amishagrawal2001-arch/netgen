"""Cards, GIDs and test addresses of the RDMA windows: each address goes to the
server that has the card, and a test runs over what the window says."""
import pytest

pytest.importorskip("PyQt5")
from tests.rdma_window import run_rdma  # noqa: E402

PREFLIGHT = """
from widgets.rdma_preflight_dialog import RdmaPreflightDialog
HEADERS = "Endpoint HCA Iface State CIDR Notes".split()
def preflight(*endpoints, **k):
    p = RdmaPreflightDialog([(a, s.url, card, 1) for a, s, card in endpoints], parent=w, **k)
    p.show(); wait(lambda: p._config_rows or p._probe_errors); pump(.15)
    return p
def fields(p): return [r["cidr_edit"].text() for r in p._config_rows]
def press(p, name):
    getattr(p, name).click(); wait(lambda: p._validate_btn.isEnabled()); pump(.05)
def set_on(s): return sorted((i["name"], i["cidr"]) for ifaces in s.states.values() for i in ifaces)
def no_addresses():
    for s in (A, B):
        for c in s.cards.values():
            c["ip"] = []; c["gids"] = s.gids(c)
"""


def test_the_chosen_cards_stay_chosen_and_are_the_ones_in_the_report():
    """Start reads the cards again. That put both lists on the first card, and
    the next test ran there."""
    out = run_rdma("""
d = blast(); d._server_device_combo.setCurrentIndex(1); d._client_device_combo.setCurrentIndex(1)
wait(lambda: all(d._card(s) in d._probes for s in ("server", "client")))
d._gid_combos["client"].setCurrentIndex(d._gid_combos["client"].findData(1))
A.lasts = B.lasts = .5
for n in (1, 2):
    d._start_btn.click(); wait(lambda: len(running()) == 2); pump(.2)
    if n == 2: d._server_device_combo.setCurrentIndex(0)
    wait(lambda: len(d._run_log) == n)
say(starts=[(s["at"], s["role"], s["device"], s["gid_index"]) for s in starts()],
    chosen=[d._card(s)[1] for s in ("server", "client")], gid=d._gid_combos["client"].currentData(),
    report=[[x["hca"] for x in e["endpoint_details"]] for e in d._run_log],
    card=[x["device"]["name"] for x in d._run_log[1]["endpoint_details"]])
""")
    assert out["starts"] == [["A", "server", "mlx5_1", 3]] * 2 + [["B", "client", "mlx5_1", 1]] * 2
    assert out["chosen"] == ["mlx5_0", "mlx5_1"] and out["gid"] == 1
    assert out["report"] == [["mlx5_1", "mlx5_1"]] * 2 and out["card"] == ["mlx5_1", "mlx5_1"]


@pytest.mark.parametrize("window", ["blast()", 'topology("A mlx5_0", "B mlx5_0")'], ids=["blast", "topology"])
def test_the_report_has_the_cards_as_they_are_at_the_start(window):
    """An address or a rate that changed after the window was opened."""
    out = run_rdma(f"""
d = {window}; rates = []
for n, speed in enumerate(("200 Gb/sec (4X HDR)", "400 Gb/sec (4X NDR)"), 1):
    for s in (A, B): s.cards["mlx5_0"]["rate"] = speed
    d._start_btn.click(); wait(lambda: len(d._run_log) == n); pump(.1)
    rates.append([x["device"]["ports"][0]["rate"][:3] for x in d._run_log[-1]["endpoint_details"]] + [text(d._results_card)])
say(rates=rates)
""")
    (*first, bar), (*second, _bar) = out["rates"]
    assert first == ["200", "200"] and second == ["400", "400"] and "20.0% of 200 G line rate" in bar


@pytest.mark.parametrize("slow", ["A", "B"])
def test_each_address_goes_to_the_server_of_its_card(slow):
    """All addresses were set on one server when two have cards of one name:
    the other card got none, and this one had both ends of the test."""
    out = run_rdma(PREFLIGHT + f"""
no_addresses(); {slow}.hold.add("/api/rdma/probe")
QTimer.singleShot(250, {slow}.hold.clear)
p = preflight(("Server", A, "mlx5_0"), ("Client", B, "mlx5_0")); wait(lambda: all(fields(p)))
say(fields=fields(p)); press(p, "_apply_btn")
say(on=[set_on(A), set_on(B)], checked=[[i["cidr"] for x in s.did("test_ifaces/validate") for i in x["ifaces"]] for s in (A, B)],
    ids=[len(p.applied_state_ids().get(s.url, ())) for s in (A, B)])
wait(lambda: p._cleanup_btn.isEnabled()); press(p, "_cleanup_btn"); say(left=[set_on(A), set_on(B)], ids_left=p.applied_state_ids())
""")
    first, second = out["fields"]
    assert first != second and first.rsplit(".", 1)[0] == second.rsplit(".", 1)[0]
    assert out["on"] == [[["ens1f0np0", first]], [["ens1f0np0", second]]]
    assert out["checked"] == [[first] * (len(out["checked"][0])), [second] * (len(out["checked"][1]))]
    assert out["ids"] == [1, 1] and out["left"] == [[], []] and out["ids_left"] == {}


def test_a_second_apply_is_an_addition_and_all_are_removed_in_the_end():
    """The window kept the last answer only: the first address stayed."""
    out = run_rdma(PREFLIGHT + """
no_addresses(); d = blast()
def twice(p):
    wait(lambda: len(p._config_rows) == 2)
    for third in (51, 52):
        for host, r in enumerate(p._config_rows, 1): r["cidr_edit"].setText(f"192.168.{third}.{host}/24")
        press(p, "_apply_btn"); wait(lambda: p._apply_btn.isEnabled()); pump(.5)
    p.accept()
modal("RdmaPreflightDialog", twice); d._on_preflight_clicked()
say(on=[len(set_on(A)), len(set_on(B))], status=text(d._status_label)); d.close(); pump(.3)
say(left=[set_on(A), set_on(B)], removes=[len(s.did("test_ifaces/cleanup")) for s in (A, B)])
""")
    assert out["on"] == [2, 2] and out["removes"] == [2, 2] and out["left"] == [[], []]
    assert "removed" in out["status"]


@pytest.mark.parametrize("window", ["blast()", 'topology("A mlx5_0", "B mlx5_0")'], ids=["blast", "topology"])
def test_addresses_to_keep_stay(window):
    out = run_rdma(PREFLIGHT + f"""
no_addresses(); d = {window}
def keep(p):
    wait(lambda: all(fields(p)) and fields(p)); press(p, "_apply_btn"); p._keep_check.setChecked(True); p.accept()
modal("RdmaPreflightDialog", keep); d._on_preflight_clicked(); say(status=text(d._status_label)); d.close(); pump(.3)
say(on=[len(set_on(A)), len(set_on(B))])
""")
    assert out["on"] == [1, 1] and "Keep is on: they stay until you remove them" in out["status"]


def test_the_address_of_a_card_and_the_field_for_another_one_are_in_one_row():
    """A card that has an address gets no proposal, and the row says why."""
    out = run_rdma(PREFLIGHT + """
p = preflight(("Server", A, "mlx5_0"), ("Client", B, "mlx5_1")); t = p._probe_table
names = [t.horizontalHeaderItem(c).text() for c in range(t.columnCount())]
def cell(r, name):
    c = names.index(name); x = t.cellWidget(r, c); return (x.text() if isinstance(x, QLineEdit) else text(x)) if x else t.item(r, c) and t.item(r, c).text()
say(rows=[{n: cell(r, n) for n in names} for r in (0, 1)])
""")
    server, client = out["rows"]
    assert server["Iface"] == "ens1f0np0" and client["Iface"] == "ens1f1np1"
    assert server["Existing IPs"] == "192.0.2.10/24" and client["Existing IPs"] == "192.0.3.20/24"
    assert server["RoCE v2 GIDs"] == "1: fe80::1, 3: 192.0.2.10"
    assert server["Test CIDR"] == client["Test CIDR"] == ""
    assert server["Notes"] == "already has IPv4 (192.0.2.10/24); leave empty to skip"


def test_a_network_in_use_is_shown_and_asked_about():
    """The server warns only. Its warning was shown nowhere, and the pods of
    a Kubernetes server lost their network."""
    out = run_rdma(PREFLIGHT + """
no_addresses(); A.routes = ["10.142.0"]
p = preflight(("Server", A, "mlx5_0"), ("Client", B, "mlx5_0")); wait(lambda: all(fields(p)))
say(proposed=fields(p))
QMessageBox.question = staticmethod(lambda *a, **k: (BOXES.append(a[2]), QMessageBox.No)[1])
p._config_rows[0]["cidr_edit"].setText("10.142.0.1/24"); press(p, "_apply_btn")
say(boxes=BOXES, note=text(p._config_rows[0]["note"]), on=[set_on(A), set_on(B)])
QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Yes); press(p, "_apply_btn"); say(yes=len(set_on(A)))
""")
    assert not any(x.startswith("10.142.0.") for x in out["proposed"])
    assert len(out["boxes"]) == 1 and "cni0" in out["boxes"][0] and "cni0" in out["note"]
    assert out["on"] == [[], []] and out["yes"] == 1


SAME_HOST = """
for c in A.cards.values():
    c["ip"] = [f"192.0.2.{10 + list(A.cards.values()).index(c)}/24"]; c["gids"] = A.gids(c)
def apply(p): p._on_apply()
"""


def test_apply_and_start_takes_a_free_network_and_the_gid_of_the_new_address():
    """It used 10.142.0.1 always, and the GID index of the field: the test went
    over the old address, through lo."""
    out = run_rdma(SAME_HOST + """
A.routes, A.gid_late = ["10.142.0", "10.143.0"], .4
A.lasts = None
d = blast(A, A); d._client_device_combo.setCurrentIndex(1)
wait(lambda: all(d._card(s) in d._probes for s in ("server", "client")))
d._gid_combos["server"].setCurrentIndex(d._gid_combos["server"].findData(3))
modal("_StartBlockerConfirmDialog", apply); d._start_btn.click(); wait(lambda: len(running()) == 2)
say(on=[(i["name"], i["cidr"]) for x in A.did("test_ifaces/configure") for i in x["ifaces"]],
    starts=[(s["role"], s["gid_index"]) for s in starts()], said=d._stats_view.toPlainText())
d.close(); pump(.3); say(left=A.states, runs=len(running()))
""")
    networks = [cidr.rsplit(".", 1)[0] for _name, cidr in out["on"]]
    assert len(set(networks)) == 2 and not {"10.142.0", "10.143.0"} & set(networks)
    assert out["starts"] == [["server", 5], ["client", 5]]
    address = out["on"][0][1].split("/")[0]
    assert f"GID 5 · RoCE v2 · {address}" in out["said"]
    assert out["left"] == {} and out["runs"] == 0


def test_no_start_when_the_new_address_gets_no_gid():
    out = run_rdma(SAME_HOST + """
A.gid_late = 60; rdma_run.RdmaRunWindow._later = lambda self, name, ms, what, real=rdma_run.RdmaRunWindow._later: real(self, name, min(ms, 20) if name == "gids" else ms, what)
d = blast(A, A); d._client_device_combo.setCurrentIndex(1)
modal("_StartBlockerConfirmDialog", apply); d._start_btn.click()
wait(lambda: d._start_btn.isEnabled()); pump(.2)
say(starts=len(starts()), status=text(d._status_label), left=A.states)
""")
    assert out["starts"] == 0 and "no RoCE v2 GID for its test address" in out["status"]
    assert out["left"] == {}


def test_the_topology_uses_the_new_gid_as_well():
    out = run_rdma(SAME_HOST + """
d = topology("A mlx5_0 gid=3", "A mlx5_1")
modal("_StartBlockerConfirmDialog", apply); d._start_btn.click(); wait(lambda: d._run_log)
say(starts=[(s["role"], s["gid_index"]) for s in starts()], gids=[x["gid"] for x in d._run_log[0]["endpoint_details"]],
    used=[i["cidr"].split("/")[0] for x in A.did("test_ifaces/configure") for i in x["ifaces"]])
""")
    assert out["starts"] == [["server", 5], ["client", 5]]
    for gid, address in zip(out["gids"], out["used"]):
        assert gid == f"5 · RoCE v2 · {address}"


def test_the_preflight_check_of_one_card_with_itself():
    out = run_rdma(PREFLIGHT + """
p = preflight(("Server", A, "mlx5_0"), ("Client", A, "mlx5_0")); wait(lambda: "OK" in text(p._verdict))
t = p._probe_table
say(verdict=text(p._verdict), states=[t.item(r, 3).text() for r in (0, 1)])
""")
    assert "perftest should start cleanly" in out["verdict"]
    assert "this measures the card, not the cable" in out["verdict"]
    assert out["states"] == ["ACTIVE", "ACTIVE"]


@pytest.mark.parametrize("change, said", [
    ("A.wrong['/api/rdma/probe'] = (500, {'error': 'no sysfs'})", "Could not check mlx5_0 on "),
    ("A.installed = False", "perftest is not installed"),
    ("gid = dict(gid_indexes=[2, None])", "there is no GID index 2. The card has 0, 1, 3."),
    ("gid = dict(gid_indexes=[0, None])", "is not RoCE v2"),
    ("A.cards['mlx5_0']['state'] = 'DOWN'", "port DOWN on: mlx5_0 (DOWN)"),
])
def test_the_preflight_check_promises_nothing_that_was_not_checked(change, said):
    out = run_rdma(PREFLIGHT + f"""
gid = {{}}
{change}
p = preflight(("Server", A, "mlx5_0"), ("Client", B, "mlx5_0"), **gid); wait(lambda: "Checking" not in text(p._verdict))
say(verdict=text(p._verdict))
""")
    assert said in out["verdict"] and "cleanly" not in out["verdict"]
    if "500" in change:
        assert "no sysfs" in out["verdict"] and "BLOCKER" not in out["verdict"]


def test_gids_have_the_index_that_the_card_knows_them_by():
    """The list of the server leaves empty places out: 3 was shown as 2."""
    out = run_rdma("""
def index(d, side):
    c = d._gid_combos[side]; return [c.itemText(i) for i in range(c.count())]
d = blast(); say(blast=index(d, "server"))
from widgets.rdma_topology_dialog import _EndpointPickerDialog
p = _EndpointPickerDialog([(A.url, "TG 0")], parent=w); p.show()
wait(lambda: p._tree.topLevelItem(0).childCount()); item = p._tree.topLevelItem(0).child(0)
item.setCheckState(0, Qt.Checked); wait(lambda: p._tree.itemWidget(item, 3).count() > 1); c = p._tree.itemWidget(item, 3)
say(picker=[c.itemText(i) for i in range(c.count())]); c.setCurrentIndex(3); p._on_accept(); say(line=p.selected_lines()[0].split(" ", 1)[1])
""")
    real = ["0 · RoCE v1 · fe80::1", "1 · RoCE v2 · fe80::1", "3 · RoCE v2 · 192.0.2.10"]
    assert out["blast"] == ["automatic: 3 · RoCE v2 · 192.0.2.10"] + real
    assert out["picker"] == ["automatic"] + real and out["line"] == "mlx5_0 gid=3"


def test_a_card_with_ipv6_only_can_test():
    out = run_rdma("""
for s, n in ((A, 1), (B, 2)):
    c = s.cards["mlx5_0"]; c["ip"] = [f"2001:db8::{n}/64"]
    c["gids"] = [("0", "fe80::1", "IB/RoCE v1"), ("1", "fe80::1", "RoCE v2"), ("4", f"2001:db8::{n}", "IB/RoCE v1"), ("5", f"2001:db8::{n}", "RoCE v2")]
""" + PREFLIGHT + """
p = preflight(("Server", A, "mlx5_0"), ("Client", B, "mlx5_0")); wait(lambda: "Checking" not in text(p._verdict)); say(verdict=text(p._verdict)); p.accept()
d = blast(); d._start_btn.click(); wait(lambda: d._run_log)
say(gids=[s["gid_index"] for s in starts()])
""")
    assert "missing" not in out["verdict"] and "cleanly" in out["verdict"]
    assert out["gids"] == [5, 5]
