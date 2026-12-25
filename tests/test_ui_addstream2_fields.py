"""Add and Edit Stream offer one choice for each layer, and show only the
fields that the stream uses."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.ui_old_streams import old_stream  # noqa: E402
from tests.ui_stream_ports import run  # noqa: E402

LOOK = r'''
QMessageBox.exec_ = lambda box: QMessageBox.Save        # "Save Anyway"
def tabs_of(d): return [d.protocol_data_tabs.tabText(n) for n in range(d.protocol_data_tabs.count()) if d.protocol_data_tabs.isTabVisible(n)]
def l4(d):
    """What is ticked, can it be changed, and is there a reason why not?"""
    names = {"None": "l4_none", "ICMP": "l4_icmp", "IGMP": "l4_igmp", "TCP": "l4_tcp", "UDP": "l4_udp", "RoCEv2": "l4_rocev2", "UEC": "l4_uec"}
    return [name for name, one in names.items() if getattr(d, one).isChecked()] + [d.l4_udp.isEnabled(), any("needs IPv4" in one.text() for one in d.findChildren(QLabel))]
def shown(d, *names): return [name for name in names if getattr(d, name).isVisibleTo(getattr(d, name).parentWidget())]
def new(look): left("TG 0 - ens1f0np0"); return dialog(w.open_add_stream_dialog, look)[0]
def opened(sid, look): return dialog(lambda: (select(sid), w.edit_selected_stream()), look)[0]
'''


def old(**streams):
    """A session with these streams of tests/ui_old_streams.py, as {id: kind}"""
    return ("from tests.ui_old_streams import old_stream\nSTREAMS['TG 0 - Port: ens1f0np0'] = ["
            + ", ".join(f"dict(old_stream({kind!r}), stream_id={sid!r}, name={sid!r})"
                        for sid, kind in streams.items()) + "]\nwrite_session()\n")


def test_one_protocol_in_each_layer():
    """With UDP and RoCEv2 ticked, plain UDP was saved."""
    out = run(LOOK + """
seen = []
def udp_then(name):
    def change(d):
        ipv4(d); getattr(d, name).setChecked(True); seen.append(l4(d))
    return change
left("TG 0 - ens1f0np0"); added = [add(udp_then("l4_rocev2")), add(udp_then("l4_uec")), add(udp_then("l3_arp")), add(udp_then("l3_none"))]
say(seen=seen, added=added, saved=[[s["protocol_selection"]["L3"], s["protocol_selection"]["L4"]] for s in everything()])
""")
    assert out["added"] == [True] * 4
    assert out["seen"][:2] == [["RoCEv2", True, False], ["UEC", True, False]]
    assert out["seen"][2:] == [["None", False, True]] * 2, "off, and it says why"
    assert out["saved"] == [["IPv4", "RoCEv2"], ["IPv4", "UEC"], ["ARP", "None"], ["None", "None"]]


def test_igmp_needs_ipv4():
    out = run(LOOK + """
def look(d):
    d.l3_ipv4.setChecked(True); d.l4_igmp.setChecked(True); first = l4(d), d.l4_igmp.isEnabled()
    d.l3_ipv6.setChecked(True); return first, l4(d), d.l4_igmp.isEnabled(), d.l4_none_1 is d.l4_none_2 is d.l4_none
say(got=new(look))
""")
    assert out["got"] == [[["IGMP", True, False], True], ["None", True, False], False, True]


def test_only_the_tabs_of_the_chosen_protocols():
    out = run(LOOK + """
def look(d):
    new = tabs_of(d); d.l3_none.setChecked(True); got = [new, tabs_of(d)]
    for one in ("l3_ipv4", "l4_udp", "vlan_tagged", "l4_icmp", "l4_igmp", "payload_pattern", "l3_ipv6", "l4_tcp",
                "l2_mpls", "l4_rocev2", "l4_uec", "uec_enable_rocev2_checkbox", "l3_arp", "payload_none", "vlan_untagged"):
        getattr(d, one).setChecked(True); got.append([one] + tabs_of(d))
    said = {}
    for name in ("ICMP", "IGMP"):
        t = d.protocol_data_tabs; page = t.widget([t.tabText(n) for n in range(t.count())].index(name))
        said[name] = [one.text() for one in page.findChildren(QLabel)]
    return got, said
say(got=new(look))
""")
    tabs, said = out["got"]
    assert tabs == [
        ["MAC", "IPv4", "UDP"], ["MAC"], ["l3_ipv4", "MAC", "IPv4"], ["l4_udp", "MAC", "IPv4", "UDP"],
        ["vlan_tagged", "MAC", "VLAN", "IPv4", "UDP"], ["l4_icmp", "MAC", "VLAN", "IPv4", "ICMP"],
        ["l4_igmp", "MAC", "VLAN", "IPv4", "IGMP"], ["payload_pattern", "MAC", "VLAN", "IPv4", "IGMP", "Payload"],
        ["l3_ipv6", "MAC", "VLAN", "IPv6", "Payload"], ["l4_tcp", "MAC", "VLAN", "IPv6", "TCP", "Payload"],
        ["l2_mpls", "MAC", "VLAN", "MPLS", "IPv6", "TCP", "Payload"],
        ["l4_rocev2", "MAC", "VLAN", "MPLS", "IPv6", "RoCEv2", "Payload"],
        ["l4_uec", "MAC", "VLAN", "MPLS", "IPv6", "UEC", "Payload"],
        ["uec_enable_rocev2_checkbox", "MAC", "VLAN", "MPLS", "IPv6", "RoCEv2", "UEC", "Payload"],
        ["l3_arp", "MAC", "VLAN", "MPLS", "ARP", "Payload"], ["payload_none", "MAC", "VLAN", "MPLS", "ARP"],
        ["vlan_untagged", "MAC", "MPLS", "ARP"]]
    assert len(said["ICMP"]) == len(said["IGMP"]) == 1
    assert "echo request" in said["ICMP"][0] and "membership report" in said["IGMP"][0]


def test_the_tabs_of_protocols_chosen_later_can_be_clicked():
    """After a look at Protocol Data, only the tabs of before were drawn."""
    out = run(LOOK + """
def clicked(d):
    d.tabs.setCurrentIndex(1); pump(.05); t = d.protocol_data_tabs; bar, got = t.tabBar(), []
    for n in range(t.count()):
        place = bar.tabRect(n)
        if t.isTabVisible(n) and place.width() > 0 and bar.rect().contains(place):
            QTest.mouseClick(bar, Qt.LeftButton, pos=place.center()); got.append(t.tabText(t.currentIndex()))
    d.tabs.setCurrentIndex(0); return got
def look(d):
    d.l3_none.setChecked(True); got = [clicked(d)]; ipv4(d); got.append(clicked(d)); d.vlan_tagged.setChecked(True); d.l3_ipv6.setChecked(True); d.l4_tcp.setChecked(True)
    got.append(clicked(d)); d.vlan_untagged.setChecked(True); d.l3_none.setChecked(True); got.append(clicked(d)); return got
def wrong(d):
    clicked(d); d.l3_ipv4.setChecked(True); d.source_field.setText("10.0.0.999"); ok(d); pump(.05)
    t = d.protocol_data_tabs; return t.tabText(t.currentIndex()), t.tabBar().tabRect(t.currentIndex()).width() > 0
say(new=new(look), edit=opened("s1", look), wrong=new(wrong))
""", """
STREAMS["TG 0 - Port: ens1f0np0"] = [stream("s1", "web_1")]; write_session()
""")
    later = [["MAC", "IPv4", "UDP"], ["MAC", "VLAN", "IPv6", "TCP"], ["MAC"]]
    assert out["new"] == out["edit"] == [["MAC"]] + later
    assert out["wrong"] == ["IPv4", True]


NOT_READ = ["l2_none", "vlan_stacked", "payload_from_file", "rocev2_send_cnp", "rocev2_use_perf_server",
            "rocev2_increment_source_gid", "rocev2_source_gid_step", "rocev2_increment_destination_gid",
            "rocev2_destination_gid_step", "override_checksum_checkbox", "tcp_checksum_field"]


def test_what_nothing_reads_is_not_offered():
    out = run(LOOK + f"NAMES = {NOT_READ!r}\n" + """
def look(d):
    modes = [[one.itemText(n) for n in range(one.count())] for one in (d.mac_source_mode, d.mac_destination_mode)]
    return shown(d, *NAMES), modes, [one.text() for one in d.findChildren(QLabel) if "esolve" in one.text()]
got = [new(look)]
def templates(d):
    seen = set()
    for n in range(d.template_combo.count()):
        d.template_combo.setCurrentIndex(n); seen |= set(shown(d, *NAMES))
    return sorted(seen)
say(got=got, templates=new(templates))
""")
    assert out["got"] == [[[], [["Fixed", "Increment", "Decrement"]] * 2, []]] and out["templates"] == []


def test_an_old_stream_shows_what_is_really_sent():
    """Its value stays until the user picks another one, and can be taken back."""
    out = run(LOOK + f"NAMES = {NOT_READ!r}\n" + """
def look(d):
    texts = [getattr(d, one).text() for one in shown(d, *NAMES) if isinstance(getattr(d, one), QAbstractButton) and "checksum" not in one]
    return texts, d.mac_source_mode.currentText()
def saved(sid): s = model(sid); return s["protocol_selection"]["VLAN"], s["protocol_selection"]["Payload"], s["protocol_data"]["mac"]["mac_source_mode"]
got = {sid: opened(sid, look) for sid in ("vlan", "l2", "file", "mac", "cnp")}
edit("vlan", lambda d: d.details_field.setText("x")); edit("mac", lambda d: d.details_field.setText("x")); kept = [saved("vlan"), saved("mac")]
def there_and_back(d): d.vlan_tagged.setChecked(True); return shown(d, "vlan_stacked")
back = opened("vlan", there_and_back)
edit("vlan", lambda d: d.vlan_tagged.setChecked(True)); edit("mac", lambda d: d.mac_source_mode.setCurrentText("Fixed"))
say(got=got, kept=kept, back=back, changed=[saved("vlan"), saved("mac")], again=opened("vlan", look))
""", old(vlan="stacked", l2="no l2", file="from file", mac="resolve", cnp="rocev2 with all that is not sent"))
    got = out["got"]
    assert got["vlan"][0] == ["Stacked (one tag is sent)"] and got["l2"][0] == ["None (Ethernet II is sent)"]
    assert got["file"][0] == ["From File (zeros are sent)"]
    assert got["mac"][1] == "Resolve (sent as typed)" and got["vlan"][1] != "Resolve (sent as typed)"
    assert "Send CNP (not sent)" in got["cnp"][0] and len(got["cnp"][0]) == 4
    assert out["kept"][0][0] == "Stacked" and out["kept"][1][2] == "Resolve"
    assert out["back"] == ["vlan_stacked"]
    assert out["changed"][0][0] == "Tagged" and out["changed"][1][2] == "Fixed"
    assert out["again"][0] == []


def test_only_the_value_of_the_chosen_size_rate_and_duration():
    out = run(LOOK + """
SIZE, RATE = ("frame_size", "frame_min", "frame_max"), ("stream_pps_rate", "stream_bit_rate", "stream_load_percentage", "stream_duration_field")
def look(d):
    got = {}
    for kind in ("Fixed", "Random", "IMIX"):
        d.frame_type.setCurrentText(kind); got[kind] = shown(d, *SIZE), [one.text() for one in d.findChildren(QLabel) if "%" in one.text() and one.isVisibleTo(d)]
    for kind in ("Packets Per Second (PPS)", "Bit Rate", "Load (%)", "Line Rate"):
        d.rate_type_dropdown.setCurrentText(kind); got[kind] = shown(d, *RATE)
    d.duration_mode_dropdown.setCurrentText("Seconds"); got["Seconds"] = shown(d, *RATE)
    return got
say(got=new(look))
""")
    got = out["got"]
    assert got["Fixed"] == [["frame_size"], []] and got["Random"] == [["frame_min", "frame_max"], []]
    assert got["IMIX"] == [[], ["58 % 64, 33 % 576 and 9 % 1518 bytes"]]
    assert got["Packets Per Second (PPS)"] == ["stream_pps_rate"] and got["Bit Rate"] == ["stream_bit_rate"]
    assert got["Load (%)"] == ["stream_load_percentage"] and got["Line Rate"] == []
    assert got["Seconds"] == ["stream_duration_field"]


def test_the_imix_line_is_what_the_server_sends():
    """The numbers of the gray line, counted in what the server builds."""
    from scapy.all import Ether, IP, UDP
    from utils.generic import _apply_frame_size
    stream = {"protocol_selection": {"frame_type": "IMIX"}, "frame_type": "IMIX"}
    sizes = [len(_apply_frame_size(Ether() / IP() / UDP(), stream)) + 4 for _ in range(4000)]
    assert set(sizes) == {64, 576, 1518}
    for size, part in ((64, 58), (576, 33), (1518, 9)):
        assert abs(100 * sizes.count(size) / len(sizes) - part) < 4, size


COUNTED = [("mac_source_mode", "mac_source_count", "mac_source_step", "Decrement"),
           ("mac_destination_mode", "mac_destination_count", "mac_destination_step", "Increment"),
           ("source_mode_dropdown", "source_increment_count", "source_increment_step", "Increment"),
           ("destination_mode_dropdown", "destination_increment_count", "destination_increment_step", "Increment"),
           ("ipv6_source_mode_dropdown", "ipv6_source_increment_count", "ipv6_source_increment_step", "Increment"),
           ("vlan_increment_checkbox", "vlan_increment_count", "vlan_increment_value", True),
           ("udp_increment_source_checkbox", "udp_source_increment_count", "udp_source_increment_step", True),
           ("increment_tcp_destination_checkbox", "tcp_destination_increment_count", "tcp_destination_increment_step", True),
           ("rocev2_qp_increment", "rocev2_qp_count", "rocev2_qp_increment_step", True)]


def test_count_and_step_are_there_only_when_it_counts():
    """A count that is switched off is 1: the count decides on the server.
    Switched on again it comes back."""
    out = run(LOOK + f"COUNTED = {COUNTED!r}\n" + """
def look(d):
    got = {}
    for how, count, step, on in COUNTED:
        way, count, step = getattr(d, how), getattr(d, count), getattr(d, step)
        off = "Fixed" if isinstance(on, str) else False
        turn = way.setCurrentText if isinstance(on, str) else way.setChecked
        seen = [count.isVisibleTo(count.window().tabs.widget(1)) or count.parentWidget().isHidden() is False]
        turn(on); seen.append(not count.parentWidget().isHidden() and count.isEnabled() and step.isEnabled())
        count.setText("7"); turn(off); seen += [not count.parentWidget().isHidden(), count.text()]
        turn(on); seen.append(count.text()); got[how] = seen
    return got
say(got=new(look))
""")
    for how, seen in out["got"].items():
        assert seen == [False, True, False, "1", "7"], (how, seen)


def test_a_port_is_a_plain_field():
    """It had a tick "Override Source Port" that was easy to miss, and the
    port was gray without it."""
    out = run(LOOK + """
def look(d):
    d.l3_ipv4.setChecked(True); d.l4_udp.setChecked(True)
    d.udp_destination_port_field.setFocus(); d.udp_destination_port_field.selectAll(); QTest.keyClicks(d.udp_destination_port_field, "5001")
    texts = [one.text() for one in d.findChildren(QCheckBox) if "verride" in one.text()]
    return texts, shown(d, "override_udp_source_port_checkbox", "override_source_port_checkbox", "udp_checksum_field", "tpid_field"), ok(d)
got = new(look); s = everything()[0]
def preset(d):
    hidden = d.bootp_xid.isVisibleTo(d.udp_group); d.udp_preset_combo.setCurrentText("BOOTP/DHCPv4 (client→server 68→67)")
    d.override_udp_checksum_checkbox.setChecked(True)
    return hidden, d.bootp_xid.isVisibleTo(d.udp_group), d.udp_source_port_field.text(), shown(d, "udp_checksum_field", "udp_bootp_enable_checkbox")
say(got=got, port=s["protocol_data"]["udp"]["udp_destination_port"], own=s["override_settings"], preset=new(preset))
""")
    assert out["got"] == [[], [], True]
    assert out["port"] == "5001"
    assert out["own"]["override_destination_udp_port"] and not out["own"]["override_source_udp_port"]
    assert out["preset"] == [False, True, "68", ["udp_checksum_field"]]


def test_an_emptied_port_is_not_saved_and_0_is():
    """It was stored as "", and the server ended the stream with an error."""
    out = run(LOOK + """
def empty(d):
    ipv4(d)
    for field in (d.udp_source_port_field, d.source_port_field, d.udp_destination_port_field, d.destination_port_field):
        field.setFocus(); QTest.keyClicks(field, "7"); field.selectAll(); QTest.keyClick(field, Qt.Key_Delete)
    refused = not ok(d), [line.split(":")[0].strip(" •") for line in BOXES[-1][2].splitlines() if "•" in line]
    d.udp_source_port_field.setText("0"); d.udp_destination_port_field.setText("0"); return refused, ok(d)
def ports(s): return [s["protocol_data"][l4][f"{l4}_{side}_port"] for l4 in ("udp", "tcp") for side in ("source", "destination")]
added = new(empty); got = [ports(everything()[-1])]; closed = opened("s1", empty); got.append(ports(model("s1")))
say(ok=[added, closed], got=got)
""", old(s1="udp"))
    assert out["ok"][0] == [[True, ["UDP source port", "UDP destination port"]], True]
    assert out["got"] == [["0"] * 4] * 2


def test_dhcpv6_has_no_fields_of_dhcpv4():
    """Nothing in a DHCPv6 Solicit comes from them."""
    out = run(LOOK + """
def look(d):
    ipv4(d); page, got = d.udp_group, {}
    for name in ("DHCPv6 (546→547)", "BOOTP/DHCPv4 (client→server 68→67)", "DNS (53)", "DHCPv6 (546→547)", "Custom"):
        d.udp_preset_combo.setCurrentText(name)
        got.setdefault(name[:6], []).append([d.bootp_msg_type.isVisibleTo(page), d.bootp_hostname.isVisibleTo(page), d.udp_bootp_enable_checkbox.isChecked(),
                                             [one.text() for one in page.findChildren(QLabel) if "Solicit" in one.text() and one.isVisibleTo(page)]])
    return got
say(got=new(look), old=opened("s1", lambda d: (d.bootp_msg_type.isVisibleTo(d.udp_group), d.udp_bootp_enable_checkbox.isVisibleTo(d.udp_group))))
""", old(s1="dhcp without a preset"))
    got, one_line = out["got"], ["A DHCPv6 Solicit is sent. There is nothing more to set."]
    assert got["DHCPv6"] == [[False, False, True, one_line]] * 2
    assert got["BOOTP/"] == [[True, True, True, []]]
    assert got["DNS (5"] == got["Custom"] == [[False, False, False, []]]
    assert out["old"] == [True, True]


def test_the_engine_tab_shows_the_values_of_its_engine():
    out = run(LOOK + """
def look(d):
    got, names = {}, ("dpdk_params_group", "rdma_params_group", "rx_engine_combo", "dpdk_enable_checkbox")
    page = d.variable_fields_tab.layout()
    for engine in ("scapy", "dpdk", "rdma"):
        d.engine_combo.setCurrentIndex(d.engine_combo.findData(engine)); got[engine] = shown(d, *names), d.dpdk_enable_checkbox.isChecked()
    got["order"] = [page.indexOf(d.dpdk_params_group), page.indexOf(d.rdma_params_group)]
    box = d.rx_port_dropdown; box.setCurrentIndex(next(n for n in range(box.count()) if "ens1f1np1" in box.itemText(n)))
    got["measured"] = shown(d, *names); d.flow_tracking_checkbox.click(); got["not measured"] = shown(d, *names)
    return got, [one.text() for one in d.variable_fields_tab.findChildren(QLabel)]
say(got=new(look))
""")
    got, texts = out["got"]
    assert got["scapy"] == [[], False] and got["dpdk"] == [["dpdk_params_group"], True]
    assert got["rdma"] == [["rdma_params_group"], False] and got["order"] == [1, 2]
    assert "rx_engine_combo" in got["measured"] and "rx_engine_combo" not in got["not measured"]
    assert {"Send with", "Count with", "TX cores"} <= set(texts)
