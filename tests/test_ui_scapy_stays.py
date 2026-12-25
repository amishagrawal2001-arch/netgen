"""A stream that the user wants to send with Scapy never asks for DPDK, and
Start does not say that a stream runs when nothing is sent."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.ui_stream_ports import run  # noqa: E402

LINE_RATE, BLAST, PING = "udp_line_rate_64b", "dpdk_blast_e2e", "icmp_echo"
DPDK = {"dpdk_installed": True, "tx_worker_exists": True, "hugepages_configured": True}
STATUS = """
for s, status in zip(SERVERS, %r):
    s.answers["/api/dpdk/status"] = status
    s.answers["/api/interfaces/ens1f1np1/rx_engine_advice"] = {"recommended": "scapy", "reason": "x"}
"""
STEPS = """
def template(d, key): d.template_combo.setCurrentIndex(d.template_combo.findData(key)); pump(.15)
def send(d, engine): d.engine_combo.setCurrentIndex(d.engine_combo.findData(engine))
def click(d, engine): send(d, engine); d.engine_combo.activated.emit(d.engine_combo.currentIndex())
def count(d, engine): d.rx_engine_combo.setCurrentIndex(d.rx_engine_combo.findData(engine))
def measured(d): d.rx_port_dropdown.setCurrentIndex(d.rx_port_dropdown.findText("ens1f1np1", Qt.MatchContains))
def look(d): return [d.engine_combo.currentData(), d.rx_engine_combo.currentData(), d.tabs.tabText(2)]
def stored(): s = everything()[-1]; return [s["engine"], s["rx_engine"], s["dpdk_enable"], s["protocol_selection"]["dpdk_enable"]]
"""


def add(*steps, servers=(DPDK, DPDK), port="TG 0 - ens1f0np0", more=""):
    """What the window shows after these steps, and what is stored"""
    return run(STEPS + f"""
left({port!r}); seen, line = [], []
def go(d):
    measured(d)
    for name, value in {steps!r}: globals()[name](d, value); seen.append(look(d)); line.append(d._traffic_template_summary.text())
said = add(go)
say(added=said, seen=seen, line=line[-1], stored=stored(), boxes=[b[1:] for b in BOXES])
""" + more, STATUS % (list(servers),))


@pytest.mark.parametrize("steps", [
    [("click", "scapy"), ("template", LINE_RATE)],      # it is on Scapy already
    [("send", "dpdk"), ("send", "scapy"), ("template", LINE_RATE)],
    [("template", LINE_RATE), ("send", "scapy")],
    [("send", "dpdk"), ("send", "scapy"), ("template", PING), ("template", LINE_RATE)],
])
def test_scapy_is_kept_when_a_template_wants_dpdk(steps):
    """The template took DPDK again, on a tab that was not open. Chosen after
    the template, Scapy sent and DPDK was still to count."""
    out = add(*steps)
    assert out["added"] is True and out["stored"] == ["scapy", "scapy", False, False]
    assert out["seen"][-1] == ["scapy", "scapy", "Engine: Scapy"]
    assert out["line"].startswith("Sent with Scapy, as you chose.")


def test_a_template_takes_dpdk_when_nobody_chose():
    out = add(("template", LINE_RATE))
    assert out["stored"] == ["dpdk", "dpdk", True, True]
    assert out["seen"][-1][2] == "Engine: DPDK" and "Sent with Scapy" not in out["line"]


def test_the_template_named_dpdk_is_the_newer_choice():
    out = add(("send", "dpdk"), ("send", "scapy"), ("template", BLAST))
    assert out["stored"] == ["dpdk", "dpdk", True, True]


def test_the_choice_for_counting_is_kept_too():
    out = add(("count", "dpdk"), ("count", "scapy"), ("template", LINE_RATE))
    assert out["stored"] == ["dpdk", "scapy", True, True]
    out = add(("template", LINE_RATE), ("count", "scapy"), ("count", "dpdk"), ("send", "scapy"))
    assert out["stored"][:2] == ["scapy", "dpdk"]


@pytest.mark.parametrize("missing", [
    {"dpdk_installed": False, "tx_worker_exists": False}, {"dpdk_installed": True, "tx_worker_exists": False}])
def test_a_template_takes_scapy_on_a_server_without_dpdk(missing):
    out = add(("template", LINE_RATE), servers=(missing, DPDK))
    assert out["stored"] == ["scapy", "scapy", False, False]
    assert out["line"].startswith("Sent with Scapy: TG 0 has no DPDK.")
    other = add(("template", LINE_RATE), servers=(missing, DPDK), port="TG 1 - ens1f0np0")
    assert other["stored"][:2] == ["dpdk", "dpdk"]
    asked_for = add(("send", "dpdk"), ("template", LINE_RATE), servers=(missing, DPDK))
    assert asked_for["stored"][0] == "dpdk"


def test_the_engine_of_a_template_follows_the_tx_port():
    out = run(STEPS + """
left(); seen = []
def go(d):
    template(d, "udp_line_rate_64b"); seen.append(look(d)[:2])
    for port in ("TG 0 - ens1f0np0", "TG 1 - ens1f0np0", "TG 0 - ens1f0np0, TG 1 - ens1f0np0"):
        d.port_input.setText(port); pump(.2); seen.append(look(d)[:2])
add(go); say(seen=seen)
""", STATUS % ([{"dpdk_installed": False, "tx_worker_exists": False}, DPDK],))
    assert out["seen"] == [["dpdk", "dpdk"], ["scapy", "scapy"], ["dpdk", "dpdk"], ["scapy", "scapy"]]


def test_it_does_not_wait_for_what_the_client_knows_already():
    """Add Stream right after the template, with a server that answers slowly."""
    out = run(STEPS + """
from traffic_client.dpdk_menu_actions import cache_dpdk_status
cache_dpdk_status(SERVERS[0].url, {"dpdk_installed": False, "tx_worker_exists": False})
left("TG 0 - ens1f0np0")
add(lambda d: d.template_combo.setCurrentIndex(d.template_combo.findData("udp_line_rate_64b")))
say(stored=stored())
""", """
def slow(_request): time.sleep(2); return {"dpdk_installed": True, "tx_worker_exists": True}
SERVERS[0].answers["/api/dpdk/status"] = slow
""")
    assert out["stored"][:2] == ["scapy", "scapy"]


def test_scapy_chosen_in_edit_counts_with_scapy():
    out = run(STEPS + """
left("TG 0 - ens1f0np0")
add(lambda d: (measured(d), template(d, "udp_line_rate_64b"))); first = stored()
seen = []
edit(everything()[0]["stream_id"], lambda d: (seen.append(look(d)), send(d, "scapy"), seen.append(look(d))))
T.selectRow(0); w.start_stream(); pump(.4)
sent = [s for _n, _w, body in asked("start") for l in body["streams"].values() for s in l][-1]
say(first=first, seen=seen, stored=stored(), sent=[sent[k] for k in ("engine", "rx_engine", "dpdk_enable")])
""", STATUS % ([DPDK, DPDK],))
    assert out["first"][:2] == ["dpdk", "dpdk"]
    assert out["seen"] == [["dpdk", "dpdk", "Engine: DPDK"], ["scapy", "scapy", "Engine: Scapy"]]
    assert out["stored"][:3] == out["sent"] == ["scapy", "scapy", False]


START = """
from traffic_client.dpdk_menu_actions import cache_dpdk_status
cache_dpdk_status(SERVERS[0].url, STATUS_0)
T.selectRow(row("a1")); w.start_stream(); pump(.4)
say(boxes=[box[1:] for box in BOXES])
"""
SESSION = """
STREAMS["TG 0 - Port: ens1f0np0"] = [stream("a1", "one", engine="dpdk", rx_engine="dpdk")]; write_session()
SERVERS[0].answers["/api/traffic/start"] = {"started_streams": [dict({
    "stream_id": "a1", "stream_name": "one", "rx_engine_requested": "dpdk", "rx_engine_actual": "scapy",
    "rx_engine_fallback_reason": "rx_worker binary missing"}, **%r)]}
"""


def start(answer, status):
    return dict(run(f"STATUS_0 = {status!r}\n" + START, SESSION % (answer,))["boxes"])


def test_start_says_when_nothing_is_sent():
    """It said "The streams run", and nothing was sent: the server has no DPDK."""
    boxes = start({"actual_engine": "dpdk"}, {"dpdk_installed": False, "tx_worker_exists": False})
    assert list(boxes) == ["Nothing Is Sent"]
    assert "TG 0 can't do that" in boxes["Nothing Is Sent"] and "• one" in boxes["Nothing Is Sent"]


def test_no_word_about_the_receiver_when_scapy_sends():
    assert start({"actual_engine": "scapy"}, DPDK) == {}


def test_the_receiver_is_still_mentioned_when_dpdk_sends():
    boxes = start({"actual_engine": "dpdk"}, DPDK)
    assert list(boxes) == ["DPDK RX fallback"] and "run." not in boxes["DPDK RX fallback"]
