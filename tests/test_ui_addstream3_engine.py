"""The Engine tab of Add and Edit Stream says what the server of the TX port
will do with the stream, and Recommend and Automatic choose the TX cores."""
import os
import sys

import pytest

pytest.importorskip("PyQt5")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.test_dpdk_only_what_the_card_needs import INSTALLED, NOTHING, NVIDIA     # noqa: E402
from tests.test_ui_dpdkpy2_sender import lab, option    # noqa: E402,F401
from tests.ui_stream_ports import run       # noqa: E402
from utils import dpdk_tx_worker as dpdk    # noqa: E402

READY = {**INSTALLED, "interfaces": [NVIDIA], "tx_worker_long_frames": True}
WINDOW = """
from widgets.stream_dialog import WARN_STYLE
def use(d, engine): d.engine_combo.setCurrentIndex(d.engine_combo.findData(engine)); pump(.05)
def said(d): pump(.05); return d._engine_hint.text(), d._engine_hint.styleSheet() == WARN_STYLE
def yellow(d): pump(.3); return "" if d._dpdk_not_ready_banner.isHidden() else d._dpdk_not_ready_banner.text()
def ask(box): BOXES.append(["", box.windowTitle(), box.informativeText()]); return ANSWER[0]
QMessageBox.exec_, ANSWER = ask, [QMessageBox.Cancel]
def new(look, *ports):
    left(*ports or ["TG 0 - ens1f0np0"]); BOXES.clear(); return dialog(w.open_add_stream_dialog, look)[0]
"""


def servers(*status):
    return "".join(f"SERVERS[{n}].answers['/api/dpdk/status'] = {one!r}\n" for n, one in enumerate(status))


def test_the_window_says_what_dpdk_does_not_send():
    """TCP was sent by Scapy, and a TTL not at all, without a word."""
    out = run(WINDOW + """
def look(d):
    got = [said(d)]; use(d, "dpdk"); got.append(said(d))
    d.l4_tcp.setChecked(True); got.append(said(d)); d.l4_udp.setChecked(True)
    d.frame_size.setText("9000"); pump(.3); got.append(said(d)); d.frame_size.setText("64")
    d.ttl_field.setText("32"); d.source_mode_dropdown.setCurrentText("Increment"); d.source_increment_count.setText("5"); d.source_increment_step.setText("2")
    got.append(said(d)); first = ok(d); ANSWER[0] = QMessageBox.Save; return got, first, ok(d), BOXES[:]
say(one=new(look), other=new(lambda d: (use(d, "dpdk"), d.frame_size.setText("9000"), pump(.3), said(d))[-1], "TG 1 - ens1f0np0"),
    added=everything())
""", servers({**READY, "tx_worker_long_frames": False}, READY))
    (scapy, plain, tcp, long, less), first, second, boxes = out["one"]
    assert "slow" in scapy[0] and plain == ["DPDK sends UDP over IPv4. Scapy sends the stream if DPDK cannot.", False]
    assert tcp == ["Scapy sends this stream: DPDK tx_worker is UDP-only; this stream uses TCP.", True]
    assert long[0].startswith("Scapy sends this stream: The DPDK program on this server can't send frames above 2,048")
    assert less == ["DPDK does not send: TTL, IP address step (it is 1).", True]
    assert (first, second, len(boxes)) == (False, True, 2)
    assert "DPDK does not send: TTL, IP address step" in boxes[0][2]
    assert dpdk.dpdk_leaves_out(out["added"][0]) == ["TTL", "IP address step (it is 1)"]
    assert out["other"] == plain, "TG 1 has the newer program"


def test_the_yellow_line_is_about_the_server_of_the_tx_port():
    """It spoke of the server that is selected on the left."""
    out = run(WINDOW + """
import widgets.dpdk_make_ready_dialog as setup
opened = []
class Setup:
    def __init__(self, url, **more): opened.append([url == SERVERS[0].url, more["selected_iface"]])
    def exec_(self): SERVERS[0].answers["/api/dpdk/status"] = GOOD
setup.MakeDpdkReadyDialog = Setup
def look(d):
    before = yellow(d); use(d, "dpdk"); got = [before, yellow(d)]
    d.port_input.setText("TG 0 - ens1f0np0"); got.append(yellow(d))
    d.port_input.setText("TG 1 - ens1f0np0"); got.append(yellow(d))
    d.port_input.setText("TG 0 - ens1f0np0, TG 0 - ens1f1np1, TG 1 - ens1f0np0"); got.append(yellow(d))
    d._dpdk_not_ready_banner.linkActivated.emit("make-ready:0"); got.append(yellow(d)); return got
say(got=new(look, "TG 1 - ens1f0np0"), opened=opened, asked=[sum("/api/dpdk/status" in one[1] for one in s.asked) for s in SERVERS])
""", servers(NOTHING, READY) + f"GOOD = {READY!r}\n")
    scapy, other, one, back, several, repaired = out["got"]
    assert scapy == other == back == "" == repaired
    assert "can't be used</b> on TG 0, the server of ens1f0np0: libdpdk or tx_worker is missing" in one
    assert "make-ready:0" in one and "TG 0, the server of ens1f0np0 and ens1f1np1" in several
    assert "TG 1" not in several and out["opened"] == [[True, "ens1f0np0"]]


# ---- a port that DPDK has ----

def test_a_server_without_dpdk_sends_with_scapy():
    """All that DPDK leaves out is sent then, so there is nothing to ask."""
    out = run(WINDOW + """
def look(d):
    use(d, "dpdk"); d.ttl_field.setText("32"); pump(.3); got = [said(d)]
    d.port_input.setText("TG 0 - ens1f0np0, TG 1 - ens1f0np0"); pump(.3); got.append(said(d)); d.port_input.setText("TG 0 - ens1f0np0"); return got, ok(d)
say(got=new(look), boxes=BOXES)
""", servers(NOTHING, READY))
    (alone, two), saved = out["got"]
    assert alone == ["Scapy sends this stream: DPDK can't be used on the server.", True]
    assert two == ["DPDK does not send: TTL.", True]
    assert saved and out["boxes"] == []


def test_a_port_of_dpdk_is_named_where_the_engine_is_chosen():
    """Only Start said it."""
    out = run(WINDOW + """
def look(d):
    got = [said(d)]; use(d, "dpdk"); got.append(said(d)); d.l4_tcp.setChecked(True); got.append(said(d))
    use(d, "scapy"); got.append(said(d)); d.port_input.setText("TG 0 - ens1f1np1"); return got + [said(d)]
say(got=new(look, "TG 0 - ens3f0"))
""", """
for one in SERVERS[0].answers["/api/interfaces"]:
    if one["name"] == "ens3f0": one.update(status="DPDK", operstate="unknown", dpdk=True, speed=0, mtu=0, mac_address="")
""" + servers(READY, READY))
    scapy, by_dpdk, tcp, neither, other = out["got"]
    assert scapy == ["DPDK has ens3f0, so Scapy can't send there. Choose DPDK here, or unbind the card.", True]
    assert by_dpdk[1] is False
    assert tcp[0].startswith("This stream can't be sent on ens3f0, because DPDK has the card.") and "UDP-only" in tcp[0]
    assert neither == ["DPDK has ens3f0, so Scapy can't send there. Unbind the card.", True]
    assert "slow" in other[0] and other[1] is False


# ---- TX cores ----

def test_line_rate_takes_as_many_cores_as_the_port_needs(request):
    """1 was saved as if the user had chosen it."""
    out = run(WINDOW + """
def rate(cores):
    def look(d):
        use(d, "dpdk"); d.rate_type_dropdown.setCurrentText("Line Rate"); first = d.dpdk_tx_cores_combo.currentText()
        if cores: d.dpdk_tx_cores_combo.setCurrentText(cores)
        return first, ok(d)
    return look
got = [new(rate(cores)) for cores in ("", "1", "4")]; left("TG 0"); four = everything()[2]["stream_id"]
model(four)["protocol_selection"]["dpdk_tx_cores"] = 4      # some old ones have it there as well
added = json.loads(json.dumps(everything())); seen = []
def automatic(d): seen.append(d.dpdk_tx_cores_combo.currentText()); d.dpdk_tx_cores_combo.setCurrentIndex(0)
closed = edit(four, automatic), edit(four, lambda d: seen.append(d.dpdk_tx_cores_combo.currentText()))
say(got=got, added=added, closed=closed, seen=seen, last=model(four))
""", servers(READY, READY))
    assert out["got"] == [["Automatic", True]] * 3
    automatic, one, four = out["added"]
    assert "dpdk_tx_cores" not in automatic and (one["dpdk_tx_cores"], four["dpdk_tx_cores"]) == (1, 4)
    assert out["closed"] == [True, True] and out["seen"] == ["4", "Automatic"]
    assert "dpdk_tx_cores" not in str(out["last"])
    lab = request.getfixturevalue("lab")    # it replaces subprocess.run, which the window needs
    lab.card("ngt0", "0000:01:00.0")
    assert [option(lab.start("ngt0", **{**stream, "stream_id": f"s{n}"}), "--tx-cores")
            for n, stream in enumerate((automatic, one, four))] == ["16", None, "4"]


ADVICE = """
ASKED_FOR = []
def advice(n):
    def answer(request):
        q = {key: value[0] for key, value in request.query.items()}
        ASKED_FOR.append([n, q["iface"], q.get("frame_size"), q.get("pps")])
        return {"ok": True, "recommended_tx_cores": CORES[q["iface"]], "explanation": "the reason", "link_speed_mbps": 25000}
    return answer
CORES = {"ens1f0np0": 16, "ens1f1np1": 4, "ens2f0np0": 8, "ens3f0": 2}
for n, s in enumerate(SERVERS): s.answers["/api/dpdk/recommend"] = advice(n)
"""


def test_recommend_asks_with_the_rate_of_the_window():
    """It always asked for line rate: its field did not exist."""
    out = run(WINDOW + """
def look(d):
    use(d, "dpdk"); got = []; box, hint = d.dpdk_tx_cores_combo, d.dpdk_tx_cores_hint
    def click():
        ASKED_FOR.clear(); hint.clear(); d.dpdk_tx_cores_recommend_btn.click(); wait(lambda: hint.text() and "Asking" not in hint.text(), 3)
        got.append([sorted(ASKED_FOR), box.currentText(), hint.text()])
    d.frame_size.setText("1500"); click()
    d.rate_type_dropdown.setCurrentText("Bit Rate"); d.stream_bit_rate.setText("10000"); click()
    d.rate_type_dropdown.setCurrentText("Load (%)"); d.stream_load_percentage.setText("50"); click()
    d.rate_type_dropdown.setCurrentText("Line Rate"); click()
    d.port_input.setText("TG 0 - ens1f1np1, TG 0 - ens2f0np0"); click()
    d.port_input.setText("TG 0 - ens1f1np1, TG 0 - ens2f0np0, TG 1 - ens3f0"); click()
    d.rate_type_dropdown.setCurrentText("Bit Rate"); d.stream_bit_rate.clear(); click(); return got
say(got=new(look))
""", servers(READY, READY) + ADVICE)
    port = [0, "ens1f0np0", "1500"]
    pps, bits, load, line, two, far, wrong = out["got"]
    assert pps == [[port + ["1000"]], "16", "the reason"]
    assert bits[0] == [port + [str(10 ** 10 // (1520 * 8))]]
    assert load[0] == [port + [str(10 ** 11 // (1520 * 8) // 2)]]       # the port has 100 Gbit/s
    assert line[0] == [port + ["0"]]
    assert two[1:] == ["8", "2 ports need 16 cores."] and len(two[0]) == 2
    assert far[1:] == ["8", "TG 0: 2 ports need 16 cores. TG 1: 1 port needs 8 cores."]
    assert wrong[0] == [] and wrong[2] == "Correct the red values first."


# ---- the rate ----

def test_the_window_says_what_a_rate_means():
    out = run(WINDOW + """
def text(d): pump(.05); return d._rate_hint.text()
def look(d):
    got = [text(d)]; d.rate_type_dropdown.setCurrentText("Load (%)"); got.append(text(d))
    use(d, "dpdk"); pump(.3); got.append(text(d)); d.port_input.setText("TG 0 - ens1f0np0, TG 0 - ens1f1np1"); got.append(text(d))
    d.port_input.setText("TG 0 - ens3f0"); pump(.5); got.append(text(d)); d.port_input.setText("TG 1 - ens3f0"); pump(.5); got.append(text(d))
    use(d, "scapy"); got.append(text(d)); d.rate_type_dropdown.setCurrentText("Bit Rate"); got.append(text(d))
    d.stream_bit_rate.clear(); got.append(text(d)); d.rate_type_dropdown.setCurrentText("Line Rate"); got.append(text(d)); use(d, "dpdk"); got.append(text(d)); return got
say(got=new(look))
""", servers(READY, READY) + ADVICE + """
SERVERS[1].answers["/api/dpdk/recommend"] = {"ok": True, "link_speed_mbps": 0}
for s in SERVERS:
    for one in s.answers["/api/interfaces"]:
        if one["name"] == "ens3f0": one.update(speed=0)
""")
    slow = "Scapy sends far less than this. Use DPDK for high rates."
    load = "50 % of 100 Gbit/s at 64 bytes = 74.4 Mpps"
    assert out["got"] == [
        "", f"{load}. {slow}", f"{load}.", f"{load} for each port.",
        "50 % of 25 Gbit/s at 64 bytes = 18.6 Mpps.",       # its server noted the speed
        "Load (%) can't be used on ens3f0: netgen doesn't know the speed of its link. "
        "Use PPS or Bit Rate, or bind the card again while its port is up.",
        f"Port speed unknown, 1 Gbit/s is assumed. 50 % of 1 Gbit/s at 64 bytes = 744,047 packets per second. {slow}",
        "100 Mbit/s at 64 bytes = 148,809 packets per second.", "", slow, ""]


@pytest.mark.parametrize("kind, key, value", [
    ("Load (%)", "stream_load_percentage", 37), ("Bit Rate", "stream_bit_rate", 9_000),
    ("Packets Per Second (PPS)", "stream_pps_rate", 12_345)])
@pytest.mark.parametrize("size", [64, 777, 9000])
def test_both_engines_send_at_the_rate_that_is_shown(lab, monkeypatch, kind, key, value, size):     # noqa: F811
    from multithreaded_traffic_gen import calculate_interval
    from utils.stream_hints import pps_of
    lab.card("ens1", "0000:01:00.0", speed="25000")
    stream = {"stream_rate_type": kind, key: str(value), "frame_size": str(size), "interface": "none0"}
    assert dpdk._resolve_target_pps(stream, "ens1", size) == pytest.approx(
        pps_of(kind, value, size, 25_000), abs=1.01)
    interval, batch = calculate_interval(kind, stream)      # nobody knows the speed of none0
    assert batch / interval == pytest.approx(pps_of(kind, value, size, 1000), abs=1.01)


# ---- ports and flags that are not what the field says ----

def test_the_window_says_what_0_and_no_flag_mean(request):
    out = run(WINDOW + """
def udp(d):
    got = [d._udp_hint.text()]; d.udp_destination_port_field.setText("0"); pump(.05); got.append(d._udp_hint.text())
    d.udp_source_port_field.setText("0"); pump(.05); got.append(d._udp_hint.text())
    d.udp_source_port_field.setText("1"); d.udp_destination_port_field.setText("4791"); pump(.05); got.append("RDMA" in d._udp_hint.text())
    d.udp_source_port_field.setText("0"); d.udp_destination_port_field.setText("0"); return got, ok(d)
def tcp(d):
    d.l4_tcp.setChecked(True); pump(.05); got = [d._tcp_hint.text()]; d.flag_ack.setChecked(False); pump(.05); return got + [d._tcp_hint.text()]
say(udp=new(udp), tcp=new(tcp), added=everything())
""")
    assert out["udp"] == [["", "0: DPDK sends 1234 > 5001.", "0: DPDK sends 1234 > 5001.", True], True]
    assert ["SYN is sent" in one for one in out["tcp"]] == [False, True]
    lab = request.getfixturevalue("lab")
    lab.card("ngt0", "0000:01:00.0")
    args = lab.start("ngt0", **{**out["added"][0], "stream_id": "s1", "dpdk_enable": True, "engine": "dpdk"})
    assert (option(args, "--src-port"), option(args, "--dst-port")) == ("1234", "5001")
