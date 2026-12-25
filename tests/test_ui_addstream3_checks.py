"""Save checks each value that is sent, beside its field: what it let through
ended the stream at Start, or was sent as something else."""
import os
import sys

import pytest

pytest.importorskip("PyQt5")
pytest.importorskip("scapy")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.test_rx_counts_its_own_stream import ONE, receiver       # noqa: E402,F401
from tests.test_ui_addstream1_loss_mark import on_wire      # noqa: E402,F401
from tests.test_ui_exact_numbers import numbers, sender     # noqa: E402,F401
from tests.ui_stream_ports import run       # noqa: E402

RED = '''
def red(d): return {name: one.toolTip() for name, one in vars(d).items()
                    if isinstance(one, QLineEdit) and "#dc2626" in one.styleSheet()}
def saves(d):
    BOXES.clear(); return ok(d), [box[2] for box in BOXES]
def new(look): left("TG 0 - ens1f0np0"); return dialog(w.open_add_stream_dialog, look)[0]
'''
# What is chosen, the field, a wrong value, what is said, a right one
WRONG = {
    "udp port": ("", "udp_source_port_field", "", "from 0 to 65535", "0"),
    "tcp port": ("d.l4_tcp.setChecked(True)", "destination_port_field", "", "from 0 to 65535", "80"),
    "udp ports that end too high": (
        "d.udp_increment_source_checkbox.setChecked(True); d.udp_source_port_field.setText('65000'); "
        "d.udp_source_increment_step.setText('100'); d.udp_source_increment_count.setText('6')", "udp_source_increment_count", "7",
        "counts from 65000 up to 65600, and the highest is 65535. Choose a smaller Count or Step.", "6"),
    "tcp ports that end too high": (
        "d.l4_tcp.setChecked(True); d.destination_port_field.setText('65535'); "
        "d.increment_tcp_destination_checkbox.setChecked(True); d.tcp_destination_increment_count.setText('1')", "tcp_destination_increment_count", "2", "up to 65536", "1"),
    "vlans that end too high": (
        "d.vlan_tagged.setChecked(True); d.vlan_id_field.setText('4000'); "
        "d.vlan_increment_checkbox.setChecked(True)", "vlan_increment_count", "96", "up to 4095", "95"),
    "tcp sequence": ("d.l4_tcp.setChecked(True)", "sequence_number_field", "4294967296",
                     "from 0 to 4294967295", "4294967295"),
    "ttl": ("", "ttl_field", "", "a number from", "1"),
    "tpid": ("d.vlan_tagged.setChecked(True); d.override_tpid_checkbox.setChecked(True)", "tpid_field", "8",
             "2 bytes in hex", "88 A8"),
    "arp": ("d.l3_arp.setChecked(True)", "arp_target_ip", "10.0.0", "valid IPv4", "10.0.0.9"),
    "arp mac": ("d.l3_arp.setChecked(True)", "arp_sender_mac", "x", "MAC", "02:00:00:00:00:09"),
    "label": ("d.l2_mpls.setChecked(True)", "mpls_labels_field", "100, 1048576", "1048575", "100, 200"),
    "label with a word": ("d.l2_mpls.setChecked(True)", "mpls_labels_field", "100, x", "'x'", "100"),
    "pattern": ("d.payload_pattern.setChecked(True)", "payload_data_field", "xyz", "isn't hex", "DE AD"),
    "hop limit": ("d.l3_ipv6.setChecked(True)", "ipv6_hop_limit_field", "", "a number from", "9"),
    "gid": ("d.l4_rocev2.setChecked(True)", "rocev2_destination_gid", "x", "IPv6", "2001:db8::9"),
    "uec": ("d.l4_uec.setChecked(True); d.uec_qp_start_field.setText('9')", "uec_qp_end_field", "8",
            "below the first", "9"),
    "size": ("", "frame_size", "9217", "9216", "9216"),
    "largest size": ("d.frame_type.setCurrentText('Random')", "frame_max", "9217", "9216", "9216"),
}


@pytest.fixture(scope="module")
def tried():
    return run(RED + f"""
out = {{}}
def try_it(change, field, wrong, right):
    def look(d):
        d.frame_size.setText("128"); exec(change); before = red(d)
        getattr(d, field).setText(wrong); bad = red(d); saved = saves(d)
        getattr(d, field).setText(right); return before, bad, saved, red(d), saves(d)
    return look
for name, (change, field, wrong, _said, right) in {WRONG!r}.items():
    out[name] = new(try_it(change, field, wrong, right))
say(**out)
""")


@pytest.mark.parametrize("name", WRONG)
def test_a_wrong_value_is_said_at_its_field(tried, name):
    _change, field, _wrong, said, _right = WRONG[name]
    before, bad, saved, after, then = tried[name]
    assert before == {} and list(bad) == [field] and said in bad[field]
    assert saved[0] is False and said in saved[1][0]
    assert after == {} and then == [True, []]


@pytest.fixture
def sent(request):
    """The frames of a stream. on_wire replaces subprocess.run, which the
    window of a test needs, so it starts late."""
    return lambda stream, **more: request.getfixturevalue("on_wire")(
        **{**stream, "stream_id": ONE, **more})


def test_65536_addresses_count_and_a_jumbo_frame_is_sent(sent):
    """More than that ended the stream; the largest frame that could be
    entered had 1518 bytes, but the server sends up to 9216."""
    from scapy.all import IP, Ether
    out = run(RED + """
def look(d):
    d.frame_size.setText("9216"); d.source_mode_dropdown.setCurrentText("Increment")
    d.source_increment_count.setText("65537"); bad = red(d); d.source_increment_count.setText("65536")
    return list(bad), saves(d)
say(got=new(look), added=everything())
""")
    assert out["got"] == [["source_increment_count"], [True, []]]
    frames = sent(out["added"][0], tx_rate={"mode": "pps", "pps": 10})
    assert {len(frame) for frame in frames} == {9212}
    assert [Ether(frame)[IP].src for frame in frames[:3]] == ["10.0.0.1", "10.0.0.2", "10.0.0.3"]


def test_the_packet_view_shows_the_label_stack(sent):
    """It showed the one label beside it. A wrong one was left out in silence."""
    from scapy.all import Ether
    from scapy.contrib.mpls import MPLS
    out = run(RED + """
def look(d):
    d.l2_mpls.setChecked(True); tree = d.packet_tree
    def shown(labels):
        d.mpls_labels_field.setText(labels); d.tabs.setCurrentIndex(0); d.tabs.setCurrentIndex(4); pump(.1)
        items, todo = [], [tree.topLevelItem(n) for n in range(tree.topLevelItemCount())]
        while todo:
            one = todo.pop(0); items.append(" ".join(one.text(c) for c in range(tree.columnCount())))
            todo += [one.child(n) for n in range(one.childCount())]
        return [line for line in items if "abel" in line]
    return [shown("100, 200"), shown("100, 1048576")], shown("100, 200") and saves(d)
say(got=new(look), added=everything())
""")
    (right, wrong), saved = out["got"]
    assert saved == [True, []]
    assert "100, 200" in str(right) and "1048575" in str(wrong)
    frame = Ether(sent(out["added"][0])[0])
    assert [frame[MPLS].label, frame[MPLS].payload.label] == [100, 200]
