"""Add and Edit Stream open the tab and the field where the wrong value is."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.ui_stream_ports import run  # noqa: E402

LOOK = r'''
def red(d): return [name for name, one in vars(d).items() if isinstance(one, QLineEdit) and "#dc2626" in one.styleSheet()]
def place(d):
    """Where the user is: tab, inner tab, field"""
    at = d.tabs.tabText(d.tabs.currentIndex()); t = d.protocol_data_tabs
    return [at, t.tabText(t.currentIndex()) if at == "Protocol Data" else "", next((name for name, one in vars(d).items() if one is d.focusWidget()), "")]
def new(look): left("TG 0 - ens1f0np0"); BOXES.clear(); return dialog(w.open_add_stream_dialog, look)[0]
'''


def test_the_first_wrong_field_is_opened():
    """The box named a field that was on another tab, behind another one."""
    out = run(LOOK + """
def look(d):
    d.resize(800, 500); ipv4(d); d.vlan_tagged.setChecked(True); got = []
    for change in (lambda: (d.vlan_id_field.clear(), d.destination_field.setText("10.0.0.999"), d.stream_pps_rate.setText("0")),
                   lambda: d.vlan_id_field.setText("5"), lambda: d.destination_field.setText("10.0.0.9"),
                   lambda: (d.stream_pps_rate.setText("5"), d.frame_size.setText("12"))):
        change(); d.tabs.setCurrentIndex(4); BOXES.clear(); closed = ok(d); pump(.05)
        got.append([closed, place(d), BOXES[0][2]])
        field = d.focusWidget(); got[-1].append(not field.visibleRegion().isEmpty())
    return got
say(got=new(look), added=len(everything()))
""")
    places = [["Protocol Data", "VLAN", "vlan_id_field"], ["Protocol Data", "IPv4", "destination_field"],
              ["Stream Control", "", "stream_pps_rate"], ["Protocol Selection", "", "frame_size"]]
    assert [one[1] for one in out["got"]] == places
    assert not any(closed for closed, *_ in out["got"]) and all(one[3] for one in out["got"])
    first = out["got"][0][2]
    assert first.index("VLAN ID: ") < first.index("Destination IPv4: ") < first.index("Packets Per Second")
    assert "Frame size: " in out["got"][3][2] and out["added"] == 0


def test_only_the_fields_that_the_stream_uses_are_wrong():
    out = run(LOOK + """
def look(d):
    d.l3_none.setChecked(True); d.source_field.setText("x"); d.ipv6_source_field.setText("x"); d.arp_sender_ip.setText("x"); d.vlan_id_field.clear()
    d.stream_bit_rate.clear(); d.stream_duration_field.clear(); d.frame_max.setText("9"); d.frame_size.setText("63")
    got = {"start": red(d)}
    d.frame_size.setText("64"); d.l3_ipv4.setChecked(True); got["ipv4"] = red(d), d.source_field.toolTip()
    d.l3_ipv6.setChecked(True); got["ipv6"] = red(d); d.l3_arp.setChecked(True); got["arp"] = red(d)
    d.l3_none.setChecked(True); d.vlan_tagged.setChecked(True); got["vlan"] = red(d); tip = d.vlan_id_field.toolTip()
    d.vlan_id_field.setText("7"); got["corrected"] = red(d), d.vlan_id_field.toolTip() != tip and "1 to 4094" in d.vlan_id_field.toolTip()
    d.rate_type_dropdown.setCurrentText("Bit Rate"); d.frame_type.setCurrentText("Random"); got["others"] = red(d)
    d.frame_min.setText("300"); d.frame_max.setText("200"); d.stream_bit_rate.setText("5"); got["order"] = red(d)
    d.frame_type.setCurrentText("IMIX"); got["imix"] = red(d)
    d.source_field.setText("10.0.0.1"); d.l3_ipv4.setChecked(True); return got, ok(d), BOXES
say(got=new(look))
""")
    got, saved, boxes = out["got"]
    assert got["start"] == ["frame_size"]
    assert got["ipv4"][0] == ["source_field"] and "valid IPv4" in got["ipv4"][1]
    assert got["ipv6"] == ["ipv6_source_field"] and got["arp"] == ["arp_sender_ip"] and got["vlan"] == ["vlan_id_field"]
    assert got["corrected"] == [[], True], "the field says again what it is for"
    assert sorted(got["others"]) == ["frame_max", "stream_bit_rate"]
    assert got["order"] == ["frame_max"] and got["imix"] == []
    assert saved and boxes == []


def test_the_ports_are_opened_as_well():
    out = run(LOOK + """
def look(d):
    d.port_input.setText(""); d.tabs.setCurrentIndex(3); closed = ok(d); pump(.05)
    return closed, d.tabs.currentIndex(), d.port_input is d.focusWidget() or d.port_input.isAncestorOf(d.focusWidget()), BOXES[0][1]
say(got=new(look))
""")
    assert out["got"] == [False, 0, True, "No Port"]
