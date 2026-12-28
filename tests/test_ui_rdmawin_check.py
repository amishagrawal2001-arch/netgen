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
    for r, cidr in zip(p._config_rows, ("10.142.0.1/24", "10.143.0.1/24")): r["cidr_edit"].setText(cidr)
    p._keep_check.setChecked(True); press(p, "_apply_btn"); p.accept()
modal("RdmaPreflightDialog", keep); d._on_preflight_clicked(); d.close(); pump(.1); A.asked.clear()
d = one_server(); start(d)
say(state=d._run_log and d._run_log[0]["state"], status=text(d._status_label), set=set_by(A), over=over())
d.close(); wait(lambda: A.did("test_ifaces/cleanup")); pump(.1); say(left=[c["ip"] for c in A.cards.values()])
""")
    assert out["state"] == "done", out["status"]
    assert out["set"] == [["ens1f0np0", "10.77.0.1/24"], ["ens1f1np1", "10.78.0.1/24"]]
    assert out["over"] == [["server", "mlx5_0", "10.77.0.1"], ["client", "mlx5_1", "10.78.0.1"]]
    assert out["left"] == [["192.0.2.10/24", "10.142.0.1/24"], ["192.0.2.11/24", "10.143.0.1/24"]]


@pytest.mark.parametrize("window", ["one_server()", 'topology("A mlx5_0", "A mlx5_1")'], ids=["blast", "topology"])
def test_kept_addresses_are_used_after_stop_as_well(window):
    """They stayed on the cards, but the window forgot them: the next Start
    asked to repair the network, or went over the other addresses."""
    out = run_rdma(BEGIN + f"""
one_subnet(); d = {window}; asked = []
def keep(p):
    wait(lambda: p._config_rows and p._config_rows[1]["cidr_edit"].text()); p._keep_check.setChecked(True); press(p, "_apply_btn"); p.accept()
modal("RdmaPreflightDialog", keep); d._on_preflight_clicked()
A.lasts = None; d._start_btn.click(); wait(lambda: len(running()) == 2); d._stop_btn.click(); pump(.1); before = over()
modal("_StartBlockerConfirmDialog", lambda p: (asked.append(p.windowTitle()), p._on_continue()))
d._start_btn.click(); wait(lambda: len(running()) == 2)
say(asked=asked, before=before, after=over()[len(before):])
""")
    assert out["asked"] == []
    assert out["before"] == out["after"] == [["server", "mlx5_0", "10.142.0.1"], ["client", "mlx5_1", "10.143.0.1"]]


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
    {"iface": "ens1f0np0", "cidr": "10.142.0.1/24", "message": "Cannot find device"}]}
d = one_server(); start(d); say(starts=len(starts()), status=text(d._status_label))
""")
    assert out["starts"] == 0 and "ens1f0np0: Cannot find device" in out["status"]


def test_two_servers_test_over_test_addresses_of_one_network_only():
    """10.142.0.1 to 10.143.0.2 has no route. The other addresses of the cards
    are in one network, and were used before."""
    out = run_rdma(BEGIN + """
for s, n in ((A, 10), (B, 20)):
    for k, card in enumerate(("mlx5_0", "mlx5_1")): give(s, card, f"198.51.100.{n + k}/24")
d = topology("A mlx5_0, B mlx5_0", "A mlx5_1, B mlx5_1"); start(d)
def of(pair): return [d._gid_name((e.tg_url, e.device, 1), e.gid_index).split(" · ")[2] for e in (pair.server, pair.client)]
say(over=[of(p) for p in d._plans], state=d._run_log[0]["state"])
""")
    assert out["over"] == [["10.142.0.1", "10.143.0.1"], ["198.51.100.10", "198.51.100.21"],
                           ["198.51.100.20", "198.51.100.11"], ["10.142.0.2", "10.143.0.2"]]
    assert out["state"] == "done"


@pytest.mark.parametrize("client_has, typed, over", [
    (["198.51.100.20/24"], ["10.9.0.1/24", "10.9.0.2/24"], ["10.9.0.1", "10.9.0.2"]),
    (["198.51.100.20/24"], ["10.9.0.1/24", "10.8.0.2/24"], ["198.51.100.10", "198.51.100.20"]),
    (["198.51.100.20/24"], ["10.9.0.1/24", ""], ["198.51.100.10", "198.51.100.20"]),
    (["192.0.2.20/24", "203.0.113.20/24"], ["203.0.113.1/24", ""], ["203.0.113.1", "203.0.113.20"]),
], ids=["one network", "two networks", "only one", "in a network of the other card"])
def test_the_gid_of_both_ends_is_in_one_network(client_has, typed, over):
    out = run_rdma(BEGIN + f"""
give(A, "mlx5_0", "198.51.100.10/24"); give(B, "mlx5_0", *{client_has!r}); d = blast()
def fill(p):
    wait(lambda: len(p._config_rows) == 2)
    for r, cidr in zip(p._config_rows, {typed!r}): r["cidr_edit"].setText(cidr)
    press(p, "_apply_btn"); say(verdict=shown(p)); p.accept()
modal("RdmaPreflightDialog", fill); d._on_preflight_clicked()
d._start_btn.click(); wait(lambda: d._run_log); say(over=[x[2] for x in over()])
""")
    assert out["over"] == over
    assert "Pre-flight OK" in out["verdict"]


def test_the_preflight_check_warns_of_a_pair_without_a_common_network():
    """One card of A, two of B, none has an address. Each gets one, so one pair
    is in two networks. The check said that perftest should start cleanly."""
    out = run_rdma(BEGIN + """
for s in (A, B):
    for card in s.cards: give(s, card)
d = topology("A mlx5_0", "B mlx5_0, B mlx5_1", shape="fan_in")
def fill(p):
    wait(lambda: len(p._config_rows) == 3 and p._config_rows[2]["cidr_edit"].text()); say(before=shown(p))
    press(p, "_apply_btn"); say(after=shown(p)); p.accept()
modal("RdmaPreflightDialog", fill); d._on_preflight_clicked(); d._start_btn.click(); wait(lambda: d._run_log)
say(over=over())
""")
    assert "IP missing" in out["before"] and "No common network" not in out["before"]
    assert "No common network for Server 0 (mlx5_0) and Client 1 (mlx5_1)." in out["after"]
    assert "Client 0" not in out["after"] and "cleanly" not in out["after"]
    # That pair has no other address than the link-local ones of its cards.
    assert sorted(x[1:] for x in out["over"]) == [
        ["mlx5_0", "10.142.0.1"], ["mlx5_0", "10.142.0.2"], ["mlx5_0", "fe80::1"], ["mlx5_1", "fe80::1"]]


def test_cards_of_a_server_that_do_not_test_with_each_other_can_share_a_network():
    out = run_rdma(BEGIN + """
for s, n in ((A, 10), (B, 20)):
    for k, card in enumerate(("mlx5_0", "mlx5_1")): give(s, card, f"198.51.100.{n + k}/24")
d = topology("A mlx5_0, A mlx5_1", "B mlx5_0, B mlx5_1", shape="pairwise")
def look(p): wait(lambda: p._config_rows); say(verdict=shown(p), status=text(p._status), fields=[r["cidr_edit"].text() for r in p._config_rows]); p.accept()
modal("RdmaPreflightDialog", look); d._on_preflight_clicked()
""")
    assert "Pre-flight OK" in out["verdict"] and "trap" not in out["verdict"]
    assert out["fields"] == [""] * 4 and "has an address already" in out["status"]


def test_the_preflight_check_knows_the_addresses_that_its_window_has_set():
    out = run_rdma(BEGIN + """
one_subnet(); d = one_server(); start(d)
def look(p): wait(lambda: p._config_rows); say(verdict=shown(p), fields=[r["cidr_edit"].text() for r in p._config_rows]); p.accept()
modal("RdmaPreflightDialog", look); d._on_preflight_clicked()
""")
    assert "Pre-flight OK" in out["verdict"] and out["fields"] == ["", ""]


def test_an_address_that_the_server_can_not_remove_is_told_and_tried_again():
    """The answer had no HTTP error: "0 removed" on green, and never again."""
    out = run_rdma(BEGIN + """
one_subnet(); d = one_server(); A.no_removal = True
def pre(p):
    wait(lambda: len(p._config_rows) == 2 and p._config_rows[1]["cidr_edit"].text()); press(p, "_apply_btn"); press(p, "_cleanup_btn")
    say(status=text(p._status), kind=p._status._tint[0], button=p._cleanup_btn.isEnabled(), ids=len(p.applied_state_ids()), addresses=len(p.applied_addresses())); p.accept()
modal("RdmaPreflightDialog", pre); d._on_preflight_clicked()
d._start_btn.click(); wait(lambda: d._run_log); d._stop_btn.setEnabled(True); d._stop_btn.click(); wait(lambda: "could not remove" in text(d._status_label), 3)
say(window=text(d._status_label), n=len(A.did("test_ifaces/cleanup"))); A.no_removal = False; d.close(); pump(.3)
say(left=A.states, more=len(A.did("test_ifaces/cleanup")))
""")
    assert "Operation not permitted" in out["status"] and out["kind"] == "bad"
    assert out["button"] and out["ids"] == 1 and out["addresses"] == 2
    assert "could not remove the test addresses: ens1f0np0: RTNETLINK answers: Operation not permitted" in out["window"]
    assert out["left"] == {} and out["more"] == out["n"] + 1


def test_the_preflight_check_that_is_closed_while_it_removes():
    """The window does not test over these addresses, and removes them if the
    server did not."""
    out = run_rdma(BEGIN + """
one_subnet(); d = one_server()
def pre(p):
    wait(lambda: len(p._config_rows) == 2 and p._config_rows[1]["cidr_edit"].text()); press(p, "_apply_btn")
    A.hold.add("/api/rdma/test_ifaces/cleanup"); A.no_removal = True; p._cleanup_btn.click(); p.accept()
modal("RdmaPreflightDialog", pre); d._on_preflight_clicked(); say(known=d._test_addresses, status=text(d._status_label))
A.hold.clear(); pump(.2); A.no_removal = False; say(there=len(A.states)); d.close(); pump(.3); say(left=A.states)
""")
    assert out["known"] == {} and "are set" not in out["status"]
    assert out["there"] == 1 and out["left"] == {}


@pytest.mark.parametrize("window", ["one_server()", 'topology("A mlx5_0", "A mlx5_1")'], ids=["blast", "topology"])
@pytest.mark.parametrize("gap", ["again = d", "d.close(); again = WINDOW"], ids=["Stop", "a new window"])
def test_start_waits_until_the_old_addresses_are_removed(window, gap):
    """Directly after Stop, the check still saw the address, asked nothing, and
    the test ran over an address that went away."""
    out = run_rdma(BEGIN + f"""
give(A, "mlx5_0"); give(A, "mlx5_1"); A.lasts = None; d = {window}
modal("_StartBlockerConfirmDialog", apply); d._start_btn.click(); wait(lambda: len(running()) == 2)
A.hold.add("/api/rdma/test_ifaces/cleanup"); d._stop_btn.click(); A.asked.clear(); {gap.replace("WINDOW", window)}
A.lasts = .1; asked = []; modal("_StartBlockerConfirmDialog", lambda p: (asked.append(p.windowTitle()), apply(p)))
again._start_btn.click(); pump(.5); say(early=list(asked), sent=len(starts()), waits=text(again._status_label)); runs = len(again._run_log)
A.hold.clear(); wait(lambda: len(again._run_log) > runs); say(asked=asked, over=[x[2] for x in over()], state=again._run_log[-1]["state"])
A.hold.add("/api/rdma/test_ifaces/cleanup"); again._stop_btn.setEnabled(True); again._stop_btn.click(); A.asked.clear()
again._start_btn.click(); pump(.3); again._stop_btn.click(); A.hold.clear(); pump(.5); say(stopped=len(starts()), idle=again._start_btn.isEnabled())
""")
    assert out["early"] == [] and out["sent"] == 0 and "test addresses are removed" in out["waits"]
    assert out["asked"] == ["Missing IP address"] and out["state"] == "done"
    assert out["over"] == ["10.142.0.1", "10.143.0.1"]
    assert out["stopped"] == 0 and out["idle"]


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


DOWN = """
one_subnet(); A.cards["mlx5_2"] = dict(A.cards["mlx5_1"], iface="ens1f2np2", state="DOWN")
d = topology("A mlx5_0", "A mlx5_1, A mlx5_2", shape="fan_in")
"""
NO_ANSWER = """
d = WINDOW; A.wrong["/api/rdma/probe"] = 500, {"error": "no sysfs"}
"""


@pytest.mark.parametrize("opened, title, words, runs", [
    (DOWN, "Port is not ACTIVE", "mlx5_2 on client is DOWN", 4),
    (NO_ANSWER.replace("WINDOW", "one_server()"), "Endpoint probe failed", "server: no sysfs", 2),
    (NO_ANSWER.replace("WINDOW", 'topology("A mlx5_0", "A mlx5_1")'), "Endpoint probe failed", "server: no sysfs", 2),
], ids=["port of the second pair", "no answer, blast", "no answer, topology"])
def test_what_netgen_can_not_repair_is_told_before_the_start(opened, title, words, runs):
    """Of all pairs, not of the first one only. The user can start all the same."""
    out = run_rdma(BEGIN + opened + """
seen = []
def look(p): seen.append([p.windowTitle(), " ".join(text(x) for x in p.findChildren(QLabel)), [b.text() for b in p.findChildren(QPushButton)], len(starts())]); p._on_continue()
modal("_StartBlockerConfirmDialog", look); d._start_btn.click(); wait(lambda: d._run_log)
say(seen=seen, starts=len(starts()), set=set_by(A))
""")
    (said, body, buttons, before), = out["seen"]
    assert said == title and words in body and before == 0
    assert "Apply && Start" not in buttons and "Open Pre-flight…" in buttons
    assert out["starts"] == runs and out["set"] == []


def test_a_card_gets_one_address_however_often_it_is_in_the_test():
    """With itself, and with another card."""
    out = run_rdma(BEGIN + """
give(A, "mlx5_0"); give(A, "mlx5_1"); d = topology("A mlx5_0", "A mlx5_0, A mlx5_1", shape="fan_in"); start(d)
say(set=set_by(A), over=sorted(over()), status=text(d._status_label))
""")
    assert out["set"] == [["ens1f0np0", "10.142.0.1/24"], ["ens1f1np1", "10.143.0.1/24"]]
    assert out["over"] == [["client", "mlx5_0", "10.142.0.1"], ["client", "mlx5_1", "10.143.0.1"]] + [
        ["server", "mlx5_0", "10.142.0.1"]] * 2
    assert out["status"] == "Finished."


def test_an_error_of_the_check_is_no_network_in_use():
    out = run_rdma(BEGIN + """
one_subnet(); d = one_server(); wait(lambda: d._card("server") in d._probes)
A.do_test_ifaces_validate = lambda r: {"ok": False, "issues": [{"iface": i["name"], "cidr": i["cidr"], "severity": "error",
    "message": "iface not present"} for i in r.body["ifaces"]]}
start(d); say(status=text(d._status_label), asked=len(A.did("test_ifaces/validate")))
""")
    assert "10.142.0.1/24: iface not present" in out["status"] and "No free network" not in out["status"]
    assert out["asked"] == 1


@pytest.mark.parametrize("mtus, says, never", [
    ((9000, 9000), ["Pre-flight OK"], "MTU"),
    ((1500, 1500), ["Pre-flight OK", "The MTU of mlx5_0 is 1500", "carries 1024 B"], "Different"),
    ((1500, 9000), ["Different MTU: mlx5_0 has 1500, mlx5_0 has 9000", "can get lost"], "OK"),
    ((None, None), ["Pre-flight OK"], "MTU"),         # an older server says nothing
], ids=["9000", "1500", "different", "older server"])
def test_the_preflight_check_says_what_the_mtu_means(mtus, says, never):
    out = run_rdma(BEGIN + f"""
give(A, "mlx5_0", "198.51.100.10/24"); give(B, "mlx5_0", "198.51.100.20/24"); d = blast()
for server, mtu in zip((A, B), {mtus!r}):
    server.cards["mlx5_0"]["mtu"] = mtu
def look(p): wait(lambda: p._config_rows); say(verdict=shown(p)); p.accept()
modal("RdmaPreflightDialog", look); d._on_preflight_clicked()
""")
    for text in says:
        assert text in out["verdict"], out
    assert never not in out["verdict"]
