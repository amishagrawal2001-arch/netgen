"""A new stream can be sent as it is, and what the window says is what the
real sender puts on the wire."""
import os
import sys

import pytest

pytest.importorskip("PyQt5")
pytest.importorskip("scapy")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.test_rx_counts_its_own_stream import ONE, receiver       # noqa: E402,F401
from tests.test_ui_addstream1_loss_mark import on_wire      # noqa: E402,F401
from tests.test_ui_addstream1_ports import A, B, made       # noqa: E402
from tests.test_ui_exact_numbers import numbers, sender     # noqa: E402,F401
from tests.ui_stream_ports import run       # noqa: E402
from utils.dpdk_tx_worker import _resolve_count_flags       # noqa: E402
from utils.stream_ports import PAIRS        # noqa: E402

BROADCAST = "ff:ff:ff:ff:ff:ff"


@pytest.fixture
def sent(request):
    """The first frame of a stream. on_wire replaces subprocess.run, which the
    window of a test needs, so it starts late."""
    from scapy.all import Ether
    return lambda stream, **more: Ether(request.getfixturevalue("on_wire")(
        **{**stream, "stream_id": ONE, **more})[0])


def test_an_untouched_new_stream_is_sent(sent):
    """Save took a stream without any protocol: empty frames."""
    from scapy.all import IP, TCP, UDP
    out = run("""
left("TG 0 - ens1f0np0")
def tcp(d): d.l4_tcp.setChecked(True); return ok(d)
say(closed=[dialog(w.open_add_stream_dialog, step)[0] for step in (ok, tcp)], boxes=BOXES, added=everything())
""")
    assert out["closed"] == [True, True] and out["boxes"] == []
    udp, tcp = out["added"]
    assert (udp["engine"], udp["rx_engine"], udp["enabled"]) == ("scapy", "scapy", True)
    assert udp["stream_rate_type"] == "Packets Per Second (PPS)" and udp["stream_pps_rate"] == "1000"
    frame = sent(udp)
    assert (frame[IP].src, frame[IP].dst) == ("10.0.0.1", "11.0.0.2")
    assert (frame[UDP].sport, frame[UDP].dport, len(frame) + 4) == (1234, 5001, 64)
    frame = sent(tcp)
    assert (frame[TCP].sport, frame[TCP].dport, str(frame[TCP].flags)) == (1234, 5001, "A")


def test_without_l3_the_window_asks_and_a_pcap_file_needs_no_answer(tmp_path):
    file = tmp_path / "one.pcap"
    file.write_bytes(bytes.fromhex("d4c3b2a1") + bytes(20))
    out = run("""
def ask(box): BOXES.append(["", box.windowTitle(), box.informativeText()]); return QMessageBox.Cancel
QMessageBox.exec_ = ask; left("TG 0 - ens1f0np0")
def bare(d):
    d.l3_none.setChecked(True); first = ok(d), [b[2] for b in BOXES]; BOXES.clear()
    d.enable_pcap_checkbox.setChecked(True); d.pcap_file_path.setText(%r); return first, ok(d), BOXES[:]
say(got=dialog(w.open_add_stream_dialog, bare)[0])
""" % str(file))
    (closed, asked), pcap, boxes = out["got"]
    assert closed is False and len(asked) == 1 and "Without L3 only empty Ethernet frames" in asked[0]
    assert pcap is True and boxes == []


# ---- payload ----

def test_older_servers_get_the_pattern_too(sent):
    """They read it under another name, and sent zeros."""
    out = run("""
left("TG 0 - ens1f0np0")
def pattern(d): d.payload_pattern.setChecked(True); d.payload_data_field.setText("DE AD BE EF"); d.frame_size.setText("128"); return ok(d)
got = [dialog(w.open_add_stream_dialog, pattern)[0]]; first = json.loads(json.dumps(everything()))
sid = first[0]["stream_id"]
got.append(edit(sid, lambda d: d.stream_name.setText("other"))); renamed = json.loads(json.dumps(everything()))
got.append(edit(sid, lambda d: d.payload_data_field.setText("01"))); changed = json.loads(json.dumps(everything()))
got.append(edit(sid, lambda d: d.payload_none.setChecked(True)))
say(got=got, streams=first + renamed + changed + everything())
""")
    data = [one["protocol_data"] for one in out["streams"]]
    assert out["got"] == [True] * 4
    assert [one["payload"]["payload_data"] for one in data] == ["DE AD BE EF"] * 2 + ["01"] * 2
    assert [one.get("payload_data") for one in data] == [
        {"payload_data": "DE AD BE EF"}] * 2 + [{"payload_data": "01"}, None]
    with_both, without = out["streams"][0], dict(out["streams"][0])
    without["protocol_data"] = {key: value for key, value in data[0].items() if key != "payload_data"}
    frame = bytes(sent(with_both))
    assert frame[42:] == (b"\xde\xad\xbe\xef" * 40)[:len(frame) - 42] and len(frame) == 124
    assert frame == bytes(sent(without))


def test_an_old_stream_with_a_pattern_stays_as_it_was():
    out = run("""
before = [json.loads(json.dumps(model(s))) for s in ("s1", "s2")]
closed = [edit(s, lambda d: d.details_field.setText("x")) for s in ("s1", "s2")]
say(closed=closed, before=before, after=[model(s) for s in ("s1", "s2")])
""", """
one, two = stream("s1", "a"), stream("s2", "b")
for s in (one, two): s["protocol_selection"]["Payload"] = "Pattern"
one["protocol_data"]["payload"] = {"payload_data": "AB"}; two["protocol_data"]["payload_data"] = {"payload_data": "CD"}
STREAMS["TG 0 - Port: ens1f0np0"] = [one, two]; write_session()
""")
    assert out["closed"] == [True, True]
    for before, after in zip(out["before"], out["after"]):
        assert before["protocol_data"].get("payload_data") == after["protocol_data"].get("payload_data")
    assert [one["protocol_data"]["payload"] for one in out["after"]] == [
        {"payload_data": "AB"}, {"payload_data": "CD"}]


# ---- Increment ----

def test_an_increment_that_is_switched_off_stays_off():
    """The count decided at Save, and it was still there."""
    out = run("""
def look(d): return d.source_mode_dropdown.currentText(), d.source_increment_count.text(), d.udp_increment_source_checkbox.isChecked()
seen = []
def off(d):
    seen.append(look(d)); d.source_mode_dropdown.setCurrentText("Fixed"); d.udp_increment_source_checkbox.setChecked(False)
closed = [edit("s1", off), edit("s1", lambda d: seen.append(look(d))), edit("s2", lambda d: seen.append(look(d)))]
say(closed=closed, seen=seen, streams=[model("s1"), model("s2")])
""", """
one, two = stream("s1", "a"), stream("s2", "b")
for s in (one, two):
    s["protocol_data"].update(ipv4={"ipv4_source": "10.0.0.1", "ipv4_destination": "10.0.0.2", "ipv4_source_increment_count": "50"},
                              udp={"udp_source_port": "5", "udp_destination_port": "6", "udp_source_port_count": "8"})
one["protocol_data"]["ipv4"]["ipv4_source_mode"] = "Increment"; one["protocol_data"]["udp"]["udp_increment_source_port"] = True
STREAMS["TG 0 - Port: ens1f0np0"] = [one, two]; write_session()
""")
    assert out["closed"] == [True] * 3
    assert out["seen"][0] == ["Increment", "50", True] and out["seen"][1] == ["Fixed", "1", False]
    off, old = out["streams"]
    assert _resolve_count_flags(off) == []
    # An old one with a count only: it counted at the next Save, and still does.
    assert out["seen"][2] == ["Increment", "50", True]
    assert _resolve_count_flags(old) == ["--src-ip-count", "50", "--src-port-count", "8"]


# ---- ARP ----

def test_an_arp_request_goes_to_all(sent):
    """With an RX port it went to the MAC of that port, so nobody but this one
    could answer."""
    from scapy.all import ARP
    out = run("""
left("TG 0 - ens1f0np0"); seen = []
def show(d): seen.append(d.mac_destination_address.text())
def arp(d):
    d.rx_port_dropdown.setCurrentIndex(d.rx_port_dropdown.findText("TG 0 - ens2f0np0")); show(d)
    d.l3_arp.setChecked(True); show(d); d.arp_operation.setCurrentText("Reply"); show(d)
    d.arp_operation.setCurrentText("Request"); show(d); return ok(d)
def typed(d):
    d.mac_destination_address.setText("02:00:00:00:00:77"); d.mac_destination_address.textEdited.emit("02:00:00:00:00:77")
    d.l3_arp.setChecked(True); show(d); return ok(d)
closed = [dialog(w.open_add_stream_dialog, step)[0] for step in (arp, typed)]
def to_ip(d): show(d); d.l3_ipv4.setChecked(True); show(d)
left("TG 0"); sid = everything()[-2]["stream_id"]; saved = json.loads(json.dumps(everything()))
def back(d): d.l3_arp.setChecked(True); show(d)
closed += [edit(sid, show), edit(sid, to_ip), edit(sid, back)]
say(closed=closed, seen=seen, added=saved, last=everything(), old=[edit("s1", show), macs(model("s1"))])
""", """
one = stream("s1", "a", "TG 0 - Port: ens2f0np0", dst=mac(0, "ens2f0np0")); one["protocol_selection"].update(L3="ARP", L4="None")
STREAMS["TG 0 - Port: ens1f1np1"] = [one]; write_session()
""")
    rx = "02:00:00:00:0a:02"
    assert out["closed"] == [True] * 5
    assert out["seen"][:5] == [rx, BROADCAST, rx, BROADCAST, "02:00:00:00:00:77"]
    assert out["seen"][5:9] == [BROADCAST, BROADCAST, rx, BROADCAST]
    assert out["old"] == [True, ["00:00:00:00:00:00", rx]], "an old stream stays as it was"
    _old, arp, typed = out["added"]
    frame = sent(arp)
    assert (frame.dst, frame[ARP].op) == (BROADCAST, 1)
    assert sent(typed).dst == "02:00:00:00:00:77"


def test_both_ways_of_a_pair_go_to_all():
    (_, there), (_, back) = made([A, B], PAIRS, mac_destination_address=BROADCAST)
    macs = [one["protocol_data"]["mac"] for one in (there, back)]
    assert [one["mac_destination_address"] for one in macs] == [BROADCAST] * 2
    assert [one["mac_source_address"][-1] for one in macs] == ["a", "b"]


def test_custom_leaves_the_ports_of_a_preset():
    """It set both to 0."""
    out = run("""
left("TG 0 - ens1f0np0")
def look(d):
    def ports(): return d.udp_source_port_field.text(), d.udp_destination_port_field.text()
    d.udp_preset_combo.setCurrentText(next(name for name in d._UDP_PRESETS if name.startswith("DNS"))); got = [ports()]
    d.udp_preset_combo.setCurrentText("Custom"); return got + [ports()]
say(got=dialog(w.open_add_stream_dialog, look)[0])
""")
    dns, custom = out["got"]
    assert dns[1] == "53" and custom == dns
