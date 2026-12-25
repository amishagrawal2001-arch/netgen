"""Each template of Add Stream sends what its name says: chosen in the real
window, then given to the real senders."""
import os
import tempfile

import pytest

pytest.importorskip("PyQt5")
pytest.importorskip("scapy")
os.environ.setdefault("NETGEN_DB_PATH", os.path.join(tempfile.mkdtemp(), "n.db"))
from tests.test_rx_counts_its_own_stream import ONE, receiver   # noqa: E402,F401
from tests.test_ui_addstream1_loss_mark import on_wire      # noqa: E402,F401
from tests.test_ui_dpdkpy2_sender import lab    # noqa: E402,F401
from tests.test_ui_exact_numbers import numbers, sender     # noqa: E402,F401
from tests.ui_stream_ports import run       # noqa: E402
from utils import dpdk_tx_worker as dpdk    # noqa: E402
from utils.traffic_templates import list_templates    # noqa: E402

KEYS = [one["key"] for one in list_templates()]


@pytest.fixture(scope="module")
def saved():
    """{template: the stream that the window adds with it}"""
    return run("""
left("TG 0 - ens1f0np0")
out = {}
for key in %r:
    def choose(d):
        d.template_combo.setCurrentIndex(d.template_combo.findData(key)); return ok(d), BOXES[:]
    BOXES.clear(); closed, boxes = dialog(w.open_add_stream_dialog, choose)[0]
    out[key] = [closed, boxes, everything()[-1]]
say(**out)
""" % KEYS)


def test_no_template_brings_a_question(saved):
    assert [(key, saved[key][1]) for key in KEYS if not saved[key][0] or saved[key][1]] == []


def counts(*names, times):
    return {f"--{name}-count": str(times) for name in names}


HOST = {"--src-ip": "10.0.0.1", "--dst-ip": "10.0.0.2"}
SIZE_128 = {"--size": "124", "--vlan": None}      # the card adds the FCS
LINE_RATE = {**SIZE_128, "--pps": "0"}
# What tx_worker is told
BY_DPDK = {
    "udp_line_rate_64b": {**LINE_RATE, **HOST, "--size": "60"},
    "udp_line_rate_1500b": {**LINE_RATE, **HOST, "--size": "1496"},
    "dpdk_blast_e2e": {**LINE_RATE, **HOST},
    "dpdk_loopback_check": {**SIZE_128, **HOST, "--pps": "100000"},
    "lag_hash_test": {**LINE_RATE, "--size": "508", "--src-ip": "10.0.0.1", "--dst-ip": "10.0.1.1",
                      "--src-port": "1024", **counts("src-ip", "dst-ip", times=250),
                      **counts("src-port", times=4096), "--dst-port-count": None},
    "latency_probe": {**SIZE_128, **HOST, "--pps": "1000", "--src-port": "20001",
                      "--dst-port": "20002"},
    "vlan_tagged_udp": {**LINE_RATE, **HOST, "--vlan": "100"},
    "ipv4_dst_sweep_256": {**LINE_RATE, "--dst-ip": "10.0.0.0", "--src-ip-count": None,
                           **counts("dst-ip", times=256)},
    "ipv4_src_sweep_256": {**LINE_RATE, "--src-ip": "10.10.0.0", "--dst-ip-count": None,
                           **counts("src-ip", times=256)},
    "five_tuple_sweep_rss": {**LINE_RATE, **counts("src-ip", "dst-ip", "src-port", "dst-port",
                                                   times=256)},
    "udp_src_port_sweep_1k": {**LINE_RATE, **HOST, "--src-port": "10000", "--dst-port-count": None,
                              **counts("src-port", times=1024)},
    "udp_dst_port_sweep_1k": {**LINE_RATE, **HOST, "--dst-port": "10000", "--src-port-count": None,
                              **counts("dst-port", times=1024)},
}


@pytest.mark.parametrize("key", BY_DPDK)
def test_what_dpdk_is_told(saved, lab, key):    # noqa: F811
    stream = saved[key][2]
    lab.card("ngt0", "0000:01:00.0")
    assert (stream["engine"], stream["dpdk_enable"]) == ("dpdk", True)
    args = lab.start("ngt0", **stream)
    told = {name: args[args.index(name) + 1] if name in args else None for name in BY_DPDK[key]}
    assert told == BY_DPDK[key]
    assert dpdk.dpdk_leaves_out(stream) == []


def macs(first, last=0):
    return [f"{first}:{n // 256:02x}:{n % 256:02x}" for n in range(last, last + 150)]


# 02:0a:... are the addresses that the window makes of the MAC of the TX port.


# What Scapy puts on the wire: its layers, and the values that count up
BY_SCAPY = {
    "udp_imix": ("Ether IP UDP", {}),
    "icmp_echo": ("Ether IP ICMP", {("ICMP", "type"): [8] * 150}),
    "mac_dst_sweep_1k": ("Ether IP UDP", {("Ether", "dst"): macs("02:00:00:00")}),
    "mac_src_sweep_1k": ("Ether IP UDP", {("Ether", "src"): macs("02:0a:00:00", 1)}),
    "mac_src_and_dst_sweep_1k": ("Ether IP UDP", {
        ("Ether", "src"): macs("02:0a:00:00", 1), ("Ether", "dst"): macs("02:00:00:00", 0x200)}),
    "ipv6_dst_sweep_64": ("Ether IPv6 UDP", {
        ("IPv6", "dst"): [f"2001:db8::{n % 64 + 1:x}" for n in range(150)]}),
    "ipv6_src_sweep_64": ("Ether IPv6 UDP", {
        ("IPv6", "src"): [f"2001:db8:1::{n % 64 + 1:x}" for n in range(150)]}),
    "tcp_baseline": ("Ether IP TCP", {("TCP", "flags"): ["S"] * 150}),
    "tcp_src_port_sweep_1k": ("Ether IP TCP", {("TCP", "sport"): list(range(10000, 10150))}),
    "tcp_dst_port_sweep_1k": ("Ether IP TCP", {("TCP", "dport"): list(range(1, 151))}),
    "tcp_5tuple_sweep_rss": ("Ether IP TCP", {
        ("IP", "src"): [f"10.10.0.{n}" for n in range(150)],
        ("IP", "dst"): [f"10.20.0.{n}" for n in range(150)]}),
    "vlan_id_sweep_4k": ("Ether Dot1Q IP UDP", {("Dot1Q", "vlan"): list(range(1, 151))}),
}


@pytest.mark.parametrize("key", BY_SCAPY)
def test_what_scapy_sends(saved, on_wire, key):     # noqa: F811
    from scapy.all import Ether
    stream = saved[key][2]
    assert (stream["engine"], stream["dpdk_enable"]) == ("scapy", False)
    # At 10 packets a second each one is a batch of its own, with the next values.
    sent = on_wire(**dict(stream, stream_id=ONE, tx_rate={"mode": "pps", "pps": 10}))
    frames = [Ether(frame) for frame in sent[:150]]
    layers, values = BY_SCAPY[key]
    assert {" ".join(kind.__name__ for kind in frame.layers()[:len(layers.split())])
            for frame in frames} == {layers}
    for (layer, field), expected in values.items():
        assert [str(getattr(frame[layer], field)) for frame in frames] == list(map(str, expected))
    if key == "udp_imix":
        assert {len(frame) + 4 for frame in sent} == {64, 576, 1518}
        assert stream["frame_type"] == "IMIX"
    else:
        assert {len(frame) + 4 for frame in sent} == {int(stream["frame_size"])}


def test_every_template_is_here():
    assert sorted({**BY_DPDK, **BY_SCAPY}) == sorted(KEYS)


WINDOW = """
def look(d):
    data = d.get_stream_details()
    return {**{key: data[key] for key in ("name", "enabled", "details", "L3", "L4", "VLAN", "engine",
                                          "frame_type", "frame_size", "stream_pps_rate", "rx_port")},
            "macs": [d.mac_source_address.text(), d.mac_destination_address.text()],
            "ips": [d.source_field.text(), d.destination_field.text()], "ttl": d.ttl_field.text(),
            "loss": d.flow_tracking_checkbox.isChecked(), "tx": d.chosen_ports(),
            "box": d.template_combo.currentText(), "about": d._traffic_template_summary.text()}
def choose(d, key): d.template_combo.setCurrentIndex(d.template_combo.findData(key)); return look(d)
def new(*steps): return dialog(w.open_add_stream_dialog, lambda d: [step(d) for step in steps])[0]
left("TG 0 - ens1f0np0")
"""


def test_a_template_changes_only_what_it_has_and_custom_brings_that_back():
    """It cleared the RX port and the loss, and "Custom" changed nothing."""
    out = run(WINDOW + """
def by_user(d):
    d.stream_name.setText("mine"); d.details_field.setText("for me"); d.enabled_checkbox.setChecked(False)
    d.ttl_field.setText("9"); d.source_field.setText("10.9.9.9"); d.stream_pps_rate.setText("77")
    d.rx_port_dropdown.setCurrentIndex(d.rx_port_dropdown.findText("TG 0 - ens2f0np0"))
    d.flow_tracking_checkbox.setChecked(True)
    d.mac_destination_address.setText("02:00:00:00:00:77"); d.mac_destination_address.textEdited.emit("02:00:00:00:00:77")
    return look(d)
done = new(by_user, lambda d: choose(d, "vlan_tagged_udp"), lambda d: choose(d, "tcp_baseline"),
           lambda d: choose(d, "")); say(done=done)
""")
    mine, vlan, tcp, custom = out["done"]
    kept = ("name", "enabled", "details", "rx_port", "loss", "tx", "macs", "ttl")
    for one in (vlan, tcp, custom):
        assert {key: one[key] for key in kept} == {key: mine[key] for key in kept}
    assert mine["loss"] and "ens2f0np0" in mine["rx_port"] and mine["macs"][1].endswith(":77")
    assert (vlan["VLAN"], vlan["L4"], vlan["engine"]) == ("Tagged", "UDP", "dpdk")
    assert (tcp["VLAN"], tcp["L4"], tcp["engine"]) == ("Untagged", "TCP", "scapy")
    assert (vlan["ips"], tcp["stream_pps_rate"]) == (["10.0.0.1", "10.0.0.2"], "1000")
    assert custom == mine and vlan["about"] and not custom["about"]


def test_the_name_of_a_template_goes_with_it():
    out = run(WINDOW + """
def typed(d): d.stream_name.setText("own"); return look(d)
say(done=new(lambda d: choose(d, "udp_imix"), lambda d: choose(d, "icmp_echo"), lambda d: choose(d, ""),
             lambda d: choose(d, "icmp_echo"), typed, lambda d: choose(d, "udp_imix"), lambda d: choose(d, "")))
""")
    assert [one["name"] for one in out["done"]] == [
        "udp-imix", "icmp-flood", "", "icmp-flood", "own", "own", "own"]


def test_a_typed_word_and_enter_choose_a_template():
    """Nothing happened, and the word stayed in the box."""
    out = run(WINDOW + """
def typed(word, key):
    def do(d):
        box = d.template_combo; box.setFocus(); box.lineEdit().selectAll(); QTest.keyClicks(box, word)
        there = QApplication.activePopupWidget()
        if not there: app.setActiveWindow(d); box.setFocus()    # offscreen it stays with the closed list
        QTest.keyClick(there or box, key); pump(.05); return look(d), d.isVisible(), len(BOXES)
    return do
say(done=new(typed("imix", Qt.Key_Return), typed("nothing like this", Qt.Key_Return),
             typed("nothing like this", Qt.Key_Tab), typed("icmp", Qt.Key_Enter)))
""")
    imix, *wrong, icmp = out["done"]
    assert (imix[0]["name"], imix[0]["frame_type"], imix[0]["box"]) == ("udp-imix", "IMIX", "UDP IMIX mix")
    assert icmp[0]["L4"] == "ICMP" and icmp[0]["frame_type"] == "Fixed"
    for one in wrong:
        assert one == imix, "the last choice stays"
    assert all(one[1:] == [True, 0] for one in out["done"]), "Enter pressed Add Stream"
