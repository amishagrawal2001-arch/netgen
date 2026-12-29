"""The gray text beside the frame size of Add and Edit Stream, and the UDP
port that the client asks the server for latency with."""
import os
import sys

import pytest

pytest.importorskip("PyQt5")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.test_rx_counts_its_own_stream import ONE, receiver       # noqa: E402,F401
from tests.test_ui_addstream1_loss_mark import on_wire      # noqa: E402,F401
from tests.test_ui_exact_numbers import numbers, sender     # noqa: E402,F401
from tests.ui_stream_ports import run       # noqa: E402
from utils.stream_hints import frame_text, smallest_frame   # noqa: E402

V6 = "d.l3_ipv6.setChecked(True); "
MPLS = "d.l2_mpls.setChecked(True); d.mpls_labels_field.setText('16,17,18')"
KINDS = {
    "UDP": "", "TCP": "d.l4_tcp.setChecked(True)", "ICMP": "d.l4_icmp.setChecked(True)",
    "RoCEv2": "d.l4_rocev2.setChecked(True)", "ARP": "d.l3_arp.setChecked(True)",
    "VLAN": "d.vlan_tagged.setChecked(True)", "MPLS": MPLS,
    "IPv6 UDP": V6 + "d.l4_udp.setChecked(True)", "IPv6 TCP": V6 + "d.l4_tcp.setChecked(True)",
    "IPv6 ICMP": V6 + "d.l4_icmp.setChecked(True)", "IPv6 RoCEv2": V6 + "d.l4_rocev2.setChecked(True)",
    "IPv6 UEC": V6 + "d.l4_uec.setChecked(True)",
    "all": V6 + "d.l4_tcp.setChecked(True); d.vlan_tagged.setChecked(True); " + MPLS,
    "DHCP": "d.udp_preset_combo.setCurrentIndex(1)", "DHCP server": "d.udp_preset_combo.setCurrentIndex(2)",
    "DHCP name": "d.udp_preset_combo.setCurrentIndex(1); d.bootp_hostname.setText('host1'); d.bootp_prl.setText('1, 3')",
    "DHCPv6": V6 + "d.l4_udp.setChecked(True); d.udp_preset_combo.setCurrentIndex(3)",
}


def test_no_frame_is_shorter_than_the_window_says(request):
    """64 was accepted for IPv6 with TCP, and 78 bytes were sent."""
    streams = run(f"""
left("TG 0 - ens1f0np0"); got = {{}}
for name, how in {KINDS!r}.items():
    def look(d): exec(how); return json.loads(json.dumps(d.get_stream_details()))
    got[name] = dialog(w.open_add_stream_dialog, look)[0]
say(got=got)
""")["got"]
    wire, sizes = request.getfixturevalue("on_wire"), {}
    for name, stream in streams.items():
        frames = wire(**{**stream, "stream_id": ONE, "flow_tracking_enabled": False, "rx_port": "ngt1",
                         "frame_size": "64", "tx_rate": {"mode": "pps", "pps": 1000}})
        sizes[name] = {len(frame) + 4 for frame in frames}
    assert sizes == {name: {smallest_frame(stream)} for name, stream in streams.items()}
    assert sizes["IPv6 TCP"] == {78} and sizes["UDP"] == {64}


def test_the_window_says_when_a_frame_does_not_fit():
    out = run("""
def look(d):
    def text(size=None):
        if size: d.frame_size.setText(size)
        pump(.05); return d._frame_hint.text()
    got = [text(), text("1518"), text("1519")]
    d.vlan_tagged.setChecked(True); got += [text("1522"), text("1523")]; d.vlan_untagged.setChecked(True)
    d.port_input.setText("TG 0 - ens1f1np1"); got.append(text("9000"))
    d.port_input.setText("TG 0 - ens1f1np1, TG 0 - ens2f0np0, TG 0 - ens1f0np0"); got.append(text())
    d.l3_ipv6.setChecked(True); d.l4_tcp.setChecked(True); got.append(text("64"))
    d.frame_type.setCurrentText("IMIX"); got.append(text())
    seen = d._frame_hint.isVisible(); d.frame_type.setCurrentText("Fixed"); d.frame_size.setText("1519"); d.stream_name.setText("long")
    return got, seen, ok(d)
left("TG 0 - ens1f0np0"); say(got=dialog(w.open_add_stream_dialog, look)[0], boxes=BOXES)
""", """
for one in SERVERS[0].answers["/api/interfaces"]:
    if one["name"] in ("ens1f0np0", "ens2f0np0"): one.update(mtu=1500)
""")
    got, seen, saved = out["got"]
    small = "ens1f0np0 has MTU 1500, larger frames may be dropped."
    assert got == ["", "", small, "", small, "", "ens2f0np0 and ens1f0np0 have MTU 1500, larger frames may be dropped.",
                   "This packet has at least 78 bytes.", "This packet has at least 78 bytes."]
    assert seen and saved and out["boxes"] == [], "it is a hint, not a refusal"


@pytest.mark.parametrize("more, mtu, said", [
    ({"frame_type": "Random", "frame_min": "64", "frame_max": "1600"}, 1500, True),
    ({"frame_type": "Random", "frame_min": "64", "frame_max": "1518"}, 1500, False),
    ({"frame_type": "IMIX"}, 1400, True), ({"frame_type": "IMIX"}, 1500, False),
    ({"frame_size": "9000"}, 0, False),         # a card that DPDK has
    ({"frame_size": ""}, 1500, False)])
def test_the_longest_frame_counts(more, mtu, said):
    stream = {"L3": "IPv4", "L4": "UDP", "frame_type": "Fixed", "frame_size": "64", **more}
    assert bool(frame_text(stream, [("ens1", mtu)])) is said


def test_the_client_asks_for_latency_with_the_port_of_the_stream():
    """Always 4791, so a stream to another port had no latency."""
    out = run("""
asked = []
def latency(request):
    port = request.query["udp_port"][0]; asked.append(port)
    return {"ok": True, "window_samples": 5, "avg_us": 1.0, "p50_us": float(port), "p99_us": 1.0, "min_us": 1.0, "max_us": 1.0}
SERVERS[0].answers["/api/latency/stats"] = latency
seen = {}
from traffic_client import statistics_section as section
S = w.stream_statistics_table
def shown(n): return any(c.isdigit() and int(c) >= 4791 for c in (S.item(n, k).text().replace(",", "").split(".")[0].split(" ")[-1] for k in range(S.columnCount()) if S.item(n, k)))
wait(lambda: S.rowCount() == 5 and len(set(asked)) == 4 and all(map(shown, range(5))), 8)
from collections import Counter
say(asked=sorted(set(asked)), most=max(Counter(asked).values()), least=min(Counter(asked).values()), cells={S.item(n, 0).text(): [S.item(n, c).text() for c in range(S.columnCount())] for n in range(S.rowCount())})
""", """
def one(sid, l4, port):
    s = stream(sid, sid, enable_timestamps=True); s["protocol_selection"]["L4"] = l4
    s["protocol_data"]["udp"] = {"udp_destination_port": port}; return s
STREAMS["TG 0 - Port: ens1f0np0"] = [one("a", "UDP", "5000"), one("b", "UDP", "5000"), one("c", "UDP", "0"), one("d", "UDP", "6000"), one("e", "RoCEv2", "7000")]
SERVERS[0].answers["/api/streams/stats"] = {"active_streams": [{"stream_id": sid, "stream_name": sid, "interface": "ens1f0np0", "status": "running",
    "tx_count": 10, "rx_count": 10, "tx_rate": 1.0, "rx_rate": 1.0, "dpdk_enable": True, "enable_timestamps": True} for sid in "abcde"]}
write_session()
""")
    assert out["asked"] == ["4791", "5000", "5001", "6000"], out
    assert out["most"] - out["least"] <= 1, "once for each port"
    shown = {name: [port for port in ("4791", "5000", "5001", "6000")
                    if any(port in cell.replace(",", "") for cell in cells)] for name, cells in out["cells"].items()}
    assert shown == {"a": ["5000"], "b": ["5000"], "c": ["5001"], "d": ["6000"], "e": ["4791"]}, out["cells"]
