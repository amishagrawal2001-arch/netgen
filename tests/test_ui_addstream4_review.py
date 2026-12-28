"""What a review of the new Add Stream window found: numbers with a comma,
counts that are switched off, ports of the same name on two servers, answers
that come late, and values typed over those of a template."""
import os
import sys

import pytest

pytest.importorskip("PyQt5")
pytest.importorskip("scapy")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.test_ui_addstream3_checks import RED     # noqa: E402
from tests.test_ui_addstream3_engine import READY, WINDOW, servers      # noqa: E402
from tests.test_ui_addstream3_templates import WINDOW as TEMPLATES      # noqa: E402
from tests.ui_stream_ports import run       # noqa: E402
from utils import dpdk_tx_worker as dpdk    # noqa: E402
from utils.generic import get_packet_config     # noqa: E402

FIELDS = {      # the field, and what has to be chosen for it
    "stream_pps_rate": "", "udp_source_port_field": "",
    "stream_bit_rate": "d.rate_type_dropdown.setCurrentText('Bit Rate')", "frame_size": "",
    "identification_field": "", "window_field": "d.l4_tcp.setChecked(True)",
    "sequence_number_field": "d.l4_tcp.setChecked(True)",
    "uec_qp_end_field": "d.l4_uec.setChecked(True)",
    "udp_source_increment_count": "d.udp_increment_source_checkbox.setChecked(True)",
}


def test_a_comma_in_a_number_goes_away():
    """1,000 was saved, with an error in the log, and the stream sent nothing."""
    out = run(RED + f"""
def look(d):
    got = {{}}
    for field, how in {FIELDS!r}.items():
        d.l4_udp.setChecked(True); exec(how); one = getattr(d, field)
        one.clear(); QTest.keyClicks(one, "1,518"); typed = one.text()
        one.clear(); QApplication.clipboard().setText("1,519"); one.paste(); pump(.02)
        got[field] = [typed, one.text(), field in red(d)]
        if field.endswith("count"): d.udp_increment_source_checkbox.setChecked(False)
    d.l4_udp.setChecked(True); d.udp_increment_source_checkbox.setChecked(True); return got, saves(d)
from PyQt5.QtTest import QTest
got, saved = new(look); s = everything()[0]; udp = s["protocol_data"]["udp"]
say(got=got, saved=saved, stream=[s["stream_bit_rate"], s["frame_size"], udp["udp_source_port"],
    udp["udp_increment_source_port"], udp["udp_source_port_count"]])
""")
    assert out["got"] == {field: ["1518", "1519", False] for field in FIELDS}
    assert out["saved"] == [True, []]
    assert out["stream"] == ["1519", "1519", "1519", True, "1519"]


def test_edit_makes_a_number_of_one_that_was_saved_with_a_comma():
    out = run("""
edit("old", lambda d: d.details_field.setText("new")); say(s=everything()[0])
""", """
s = stream("old", "old", stream_pps_rate="10,000", stream_rate_type="Packets Per Second (PPS)", details="a, b")
s["protocol_data"]["udp"] = {"udp_source_port": "5,001", "udp_destination_port": "0080"}
STREAMS["TG 0 - Port: ens1f0np0"] = [s]; write_session()
""")["s"]
    udp, more = out["protocol_data"]["udp"], out["protocol_selection"]
    assert (more["stream_pps_rate"], udp["udp_source_port"], more["details"]) == ("10000", "5001", "new")
    assert udp["udp_destination_port"] == "0080"       # as it was: the server takes it


@pytest.mark.parametrize("on, off", [(True, False), ("Increment", "Fixed")])
def test_dpdk_counts_only_when_it_is_switched_on(on, off):
    """An older stream kept its count without the tick, and DPDK counted."""
    def told(value):
        name = "udp_increment_source_port" if isinstance(on, bool) else "ipv4_source_mode"
        count = "udp_source_port_count" if isinstance(on, bool) else "ipv4_source_increment_count"
        section = {name: value, count: "5"} if value is not None else {count: "5"}
        return dpdk._resolve_count_flags({"protocol_data": {"udp" if isinstance(on, bool) else "ipv4": section}})[1:]
    assert told(on) == ["5"] and told(off) == []
    assert told(None) == ["5"], "streams without the tick count, as they always did"
    assert dpdk._resolve_count_flags({"src_port_count": 7, "protocol_data": {"udp": {
        "udp_increment_source_port": False}}}) == ["--src-port-count", "7"], "from the API"


def test_what_is_left_of_rocev2_does_not_matter():
    left = {"rocev2": {"rocev2_destination_qp": "", "rocev2_source_qp": ""}}
    assert get_packet_config({"L4": "UDP", "protocol_data": left})["qp_dst_list"] == [0]
    left["rocev2"]["rocev2_destination_qp"], left["rocev2"]["rocev2_source_qp"] = "7", "8"
    assert get_packet_config({"L4": "RoCEv2", "protocol_data": left})["qp_dst_list"] == [7]
    assert get_packet_config({"protocol_selection": {"L4": "RoCEv2"}, "protocol_data": left})["qp_src_list"] == [8]


PORTS = """
def ports(mtu, speed): return [dict(port(name), mtu=mtu, speed=speed) for name in ("ens1f0np0", "ens2f0np0")]
"""


def test_ports_of_two_servers_are_named_with_their_server():
    out = run(PORTS + """
for n, (mtu, speed) in enumerate(((9000, 100000), (1400, 25000))):
    one = w.server_interfaces[n]; one["interfaces"] = SERVERS[n].answers["/api/interfaces"] = ports(mtu, speed)
def look(d):
    d.engine_combo.setCurrentIndex(d.engine_combo.findData("dpdk"))
    d.rate_type_dropdown.setCurrentText("Load (%)"); d.stream_load_percentage.setText("50"); d.frame_size.setText("1518")
    got = []
    for text in ("TG 0 - ens1f0np0, TG 1 - ens1f0np0", "TG 1 - ens1f0np0, TG 1 - ens2f0np0"):
        d.port_input.setText(text); pump(.2); got.append([d._rate_hint.text(), d._frame_hint.text()])
    return got
left("TG 0 - ens1f0np0"); say(got=dialog(w.open_add_stream_dialog, look)[0])
""")["got"]
    two, one = out
    assert "TG 0 - ens1f0np0: 50 % of 100 Gbit/s" in two[0] and "TG 1 - ens1f0np0: 50 % of 25 Gbit/s" in two[0]
    assert two[1].startswith("TG 1 - ens1f0np0 has MTU 1400")
    assert one[1].startswith("ens1f0np0 and ens2f0np0 have MTU 1400")


def test_an_advice_for_another_port_or_an_older_question_is_not_taken():
    """The cores of the old port were shown and saved for the new one."""
    out = run(WINDOW + """
def look(d):
    use(d, "dpdk"); d._recommend_tx_cores(); d.port_input.setText("TG 1 - ens2f0np0"); pump(.9)
    moved = [d.dpdk_tx_cores_combo.currentText(), d.dpdk_tx_cores_hint.text()]
    d.port_input.setText("TG 0 - ens1f0np0"); pump(.1)
    d._recommend_tx_cores(); d.frame_size.setText("1518"); d._recommend_tx_cores(); pump(1.2)
    return moved, [d.dpdk_tx_cores_combo.currentText(), d.dpdk_tx_cores_hint.text()]
say(got=new(look))
""", servers(READY, READY) + """
def advice(request):
    small = request.query["frame_size"][0] == "64"
    time.sleep(.5 if small else .05); return {"ok": True, "recommended_tx_cores": 16 if small else 2, "explanation": "small" if small else "large"}
SERVERS[0].answers["/api/dpdk/recommend"] = advice
""")["got"]
    assert out == [["Automatic", "The TX port has changed. Ask again."], ["2", "large"]]


def test_recommend_leaves_the_warning_about_the_receiver():
    """The number of cores was taken for the advice about the receiver."""
    out = run(WINDOW + """
from utils.stream_ports import PAIRS
def warned(d): pump(.4); return not d._rx_engine_advice_label.isHidden()
def look(d):
    use(d, "dpdk"); d.port_input.setText("TG 0 - ens1f0np0, TG 0 - ens2f0np0"); pump(.1)
    d.rx_port_dropdown.setCurrentIndex(d.rx_port_dropdown.findText(PAIRS))
    d.flow_tracking_checkbox.setChecked(True); d.rx_engine_combo.setCurrentIndex(d.rx_engine_combo.findData("dpdk"))
    first = warned(d); d._recommend_tx_cores(); pump(.3)
    d.flow_tracking_checkbox.click(); d.flow_tracking_checkbox.click(); return first, warned(d)
say(got=new(look))
""", servers(READY, READY) + """
SERVERS[0].answers["/api/dpdk/recommend"] = {"ok": True, "recommended_tx_cores": 16}
for name in ("ens1f0np0", "ens2f0np0"):
    SERVERS[0].answers[f"/api/interfaces/{name}/rx_engine_advice"] = {"recommended": "scapy", "reason": "x", "bifurcated_mellanox": True}
""")["got"]
    assert out == [True, True]


def test_the_border_is_red_as_soon_as_the_count_is_switched_on():
    out = run(RED + """
def look(d):
    d.udp_source_port_field.setText("65535"); d.udp_source_increment_count.setText("9"); before = "udp_source_increment_count" in red(d)
    d.udp_increment_source_checkbox.setChecked(True); return before, "udp_source_increment_count" in red(d)
say(got=new(look))
""")["got"]
    assert out == [False, True]


def test_what_is_typed_over_a_template_stays():
    """It was lost without a word with the next template, or with Custom."""
    out = run(TEMPLATES + """
def over(d):
    d.destination_field.setText("192.0.2.77"); d.ttl_field.setText("9"); d.frame_size.setText("300"); return look(d)
say(done=new(lambda d: choose(d, "udp_line_rate_64b"), over, lambda d: choose(d, ""),
             lambda d: choose(d, "udp_line_rate_1500b"), lambda d: choose(d, "")))
""")
    _first, typed, custom, other, again = out["done"]
    assert (custom["ips"][1], custom["ttl"], custom["frame_size"]) == ("192.0.2.77", "9", "300")
    assert custom["engine"] == "scapy" and typed["engine"] == "dpdk"     # nobody chose that
    assert (other["ips"][1], other["ttl"], other["frame_size"]) == ("10.0.0.2", "9", "1500")
    assert again == custom


def test_many_udp_ports_do_not_hold_up_the_table():
    out = run("""
from traffic_client.statistics_section import StatisticsFetchWorker
got = []; fetch = StatisticsFetchWorker([w.server_interfaces[0]], "streams", udp_ports={f"s{n}": 5000 + n for n in range(40)})
fetch.stream_stats_fetched.connect(lambda _server, rows: got.extend(rows)); began = time.monotonic(); fetch.run(); took = time.monotonic() - began
say(took=took, ports=sorted(one["_latency"]["p50_us"] for one in got))
""", """
def latency(request): time.sleep(.05); return {"ok": True, "window_samples": 5, "p50_us": int(request.query["udp_port"][0])}
SERVERS[0].answers["/api/latency/stats"] = latency
SERVERS[0].answers["/api/streams/stats"] = {"active_streams": [{"stream_id": f"s{n}", "interface": "ens1f0np0", "status": "running",
    "dpdk_enable": True, "enable_timestamps": True} for n in range(40)]}
""")
    assert out["ports"] == list(range(5000, 5040))
    assert out["took"] < 1.2, "40 requests of 50 ms one by one take 2 s"
