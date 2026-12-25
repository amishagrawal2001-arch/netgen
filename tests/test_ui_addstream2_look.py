"""Add and Edit Stream look like Add Device: the colours of the system, one
size, tabs and buttons that stay, and fields in straight rows."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.ui_stream_ports import run  # noqa: E402

PAGES = r'''
from PyQt5.QtGui import QPalette, QColor
def pages(d, everything=True):
    """Open each tab, and each tab in it, one after the other."""
    for n in range(d.tabs.count()):
        d.tabs.setCurrentIndex(n); name = d.tabs.tabText(n)
        if name != "Protocol Data":
            pump(.03); yield name; continue
        inner = d.protocol_data_tabs
        for i in range(inner.count()):
            if inner.isTabVisible(i): inner.setCurrentIndex(i); pump(.03); yield inner.tabText(i)
def all_of(d):
    for one in (d.vlan_tagged, d.l2_mpls, d.l3_ipv4, d.l4_udp, d.payload_pattern): one.setChecked(True)
'''


def test_the_window_is_dark_where_the_system_is_dark():
    out = run(PAGES + """
p = QPalette()
for role, c in ((QPalette.Window, "#1e1e1e"), (QPalette.WindowText, "#e5e5e5"), (QPalette.Base, "#171717"),
                (QPalette.Text, "#e5e5e5"), (QPalette.Button, "#2d2d2d"), (QPalette.ButtonText, "#e5e5e5")):
    p.setColor(role, QColor(c))
app.setPalette(p)
def bright(widget):
    picture = widget.grab().toImage()
    spots = [picture.pixelColor(x, y).lightness() for x in range(0, picture.width(), 5) for y in range(0, picture.height(), 5)]
    return round(sum(one > 150 for one in spots) / len(spots), 2)
def look(d):
    all_of(d); d.template_combo.setCurrentIndex(3); d.engine_combo.setCurrentIndex(1)
    d.l3_ipv4.setChecked(True); d.l4_tcp.setChecked(True); d.source_field.setText("10.0.0.999")
    return {name: bright(d) for name in pages(d)}
left("TG 0 - ens1f0np0"); say(bright=dialog(w.open_add_stream_dialog, look)[0])
""")
    assert len(out["bright"]) > 7
    assert max(out["bright"].values()) < .15, out["bright"]


def test_only_a_wrong_field_has_colours_of_its_own():
    """The sheets drew square radio buttons, a second frame around the field
    with the focus and white pages."""
    out = run(PAGES + """
def look(d):
    everything = [d, *d.findChildren(QWidget)]
    d.l3_ipv4.setChecked(True); d.source_field.setText("10.0.0.999")
    own = [[type(one).__name__, one.styleSheet()] for one in everything
           if one.styleSheet() and not isinstance(one, QLabel) and one is not d.template_combo
           and one.window() is d and not isinstance(one, QHeaderView)]
    return own, d.source_field.styleSheet(), d.source_field.height(), d.destination_field.height()
left("TG 0 - ens1f0np0"); say(got=dialog(w.open_add_stream_dialog, look)[0])
""")
    own, wrong, high, other = out["got"]
    assert [kind for kind, _ in own if kind != "PortField"] == ["QLineEdit"], own
    assert "#dc2626" in wrong and "background" not in wrong
    assert high == other, "the row gets lower when a value is wrong"


def test_the_size_is_that_of_add_device_and_nothing_scrolls():
    out = run(PAGES + """
f = app.font(); f.setPixelSize(13); app.setFont(f)      # as large as on a Mac
def bars(d):
    return [area.verticalScrollBar().maximum() for area in d.findChildren(QScrollArea)
            if area.isVisible()]
def look(d):
    room = d.screen().availableGeometry()
    got = {"opened": [d.width() <= 1020 and d.width() <= room.width(), d.height() <= room.height()],
           "least": [d.minimumWidth(), d.minimumHeight()], "most": d.maximumHeight() > 5000}
    d.resize(1020, 760); pump(.1); got["bars"], got["reach"] = {}, []
    for change in ("udp", "rdma", "dpdk", "dhcp", "rocev2"):
        if change == "rocev2": d.l4_rocev2.setChecked(True)
        if change == "dhcp": all_of(d); d.udp_preset_combo.setCurrentIndex(1)
        if change in ("rdma", "dpdk"): d.engine_combo.setCurrentIndex(d.engine_combo.findData(change))
        for name in pages(d):
            for bar in bars(d): got["bars"][f"{change} {name}"] = max(bar, got["bars"].get(f"{change} {name}", 0))
    d.tabs.setCurrentIndex(0); pump(.1)
    d.resize(800, 500); pump(.1); got["small"] = max(bars(d))
    button = d.buttons.button(QDialogButtonBox.Ok); box = d.tabs.tabBar()
    got["reach"] = [d.rect().contains(QRect(one.mapTo(d, QPoint(0, 0)), one.size())) for one in (button, box)]
    got["names"] = [box.tabRect(i).width() >= box.fontMetrics().horizontalAdvance(box.tabText(i)) for i in range(box.count())]
    got["cut"] = [name for name in pages(d) for area in d.findChildren(QScrollArea)
                  if area.isVisible() and area.horizontalScrollBar().maximum()]
    return got
left("TG 0 - ens1f0np0", "TG 0 - ens1f1np1", "TG 0 - ens2f0np0", "TG 0 - ens3f0")
say(got=dialog(w.open_add_stream_dialog, look)[0])
""")
    got = out["got"]
    assert got["opened"] == [True, True] and got["least"] == [800, 500] and got["most"]
    assert not {k: v for k, v in got["bars"].items() if v}, got["bars"]
    assert got["small"] > 0, "a small window has to scroll"
    assert got["reach"] == [True, True] and all(got["names"]) and not got["cut"], got


def test_the_template_text_takes_one_line_and_the_name_has_the_focus():
    out = run("""
def look(d):
    d.resize(800, 500); pump(.1)
    line, top, got = d._traffic_template_summary, d.tabs.y(), {}
    for n in range(d.template_combo.count()):
        d.template_combo.setCurrentIndex(n); pump(.01)
        got[d.template_combo.itemText(n)] = [d.tabs.y() - top, line.height(), len(line.text()) > 90]
    long = [t for t in d._traffic_templates_meta if len(t["summary"]) > 110][0]
    d.template_combo.setCurrentIndex(d.template_combo.findData(long["key"]))
    return got, line.toolTip() == long["summary"], line.fontMetrics().height()
def focus(d): return "name" if d.focusWidget() is d.stream_name else "port" if d.port_input.isAncestorOf(d.focusWidget()) or d.focusWidget() is d.port_input else str(d.focusWidget())
left("TG 0 - ens1f0np0"); say(got=dialog(w.open_add_stream_dialog, look)[0], one=dialog(w.open_add_stream_dialog, focus)[0])
left(); say(none=dialog(w.open_add_stream_dialog, focus)[0])
""")
    lines, tip, high = out["got"]
    assert any(long for _, _, long in lines.values()), "a long text is what moved the tabs"
    assert {moved for moved, _, _ in lines.values()} == {0} and tip
    assert max(its for _, its, _ in lines.values()) < 2 * high
    assert out["one"] == "name" and out["none"] == "port"


def test_the_names_say_what_a_field_is():
    """"Enabled: Enabled", "Media Access Protocol" and "Internet Protocol
    ver 4" were wrong, others said nothing."""
    out = run(PAGES + """
def look(d):
    all_of(d); texts = []
    for one in d.findChildren(QLabel) + d.findChildren(QAbstractButton) + d.findChildren(QGroupBox):
        texts.append(one.title() if isinstance(one, QGroupBox) else one.text())
    tips = {name: bool(getattr(d, name).toolTip()) for name in (
        "enabled_checkbox", "cfi_dei_field", "tpid_field", "mpls_experimental_field", "identification_field",
        "fragment_offset_field", "tos_dscp_custom_mode", "rocev2_solicited_event", "uec_pasid_start_field",
        "bootp_prl", "l4_uec", "rdma_gid_index_spin", "enable_timestamps_checkbox", "frame_size")}
    return [t for t in texts if t], tips, [d.tabs.tabText(n) for n in range(d.tabs.count())]
left("TG 0 - ens1f0np0"); say(got=dialog(w.open_add_stream_dialog, look)[0])
""")
    texts, tips, tabs = out["got"]
    assert texts.count("Enabled") == 1 and "Enabled:" not in texts
    assert not [one for one in texts if "Media Access Protocol" in one or "ver 4" in one or "ver 6" in one]
    assert all(tips.values()), tips
    assert tabs == ["Protocol Selection", "Protocol Data", "Engine: Scapy", "Stream Control", "Packet View", "PCAP Replay"]


def test_the_fields_of_a_page_are_below_each_other():
    out = run(PAGES + """
KINDS = (QLineEdit, QComboBox)
def look(d):
    d.resize(1020, 760); d.vlan_tagged.setChecked(True); d.l2_mpls.setChecked(True); d.l3_ipv6.setChecked(True); d.l4_rocev2.setChecked(True)
    left, cut = {}, []
    for name in pages(d):
        page = d.protocol_data_tabs.currentWidget() if d.tabs.currentIndex() == 1 else d.tabs.currentWidget()
        labels = [one for one in page.findChildren(QLabel) if one.isVisible() and one.buddy()]
        cut += [one.text() for one in labels if one.width() < one.sizeHint().width()]
        if d.tabs.currentIndex() == 1:
            left[name] = sorted({one.mapTo(page, QPoint(0, 0)).x() for one in labels if one.parentWidget() is page.widget()})
    layers = [d.protocol_data_tabs.tabText(n) for n in range(d.protocol_data_tabs.count())]
    x = lambda one: one.mapTo(d, QPoint(0, 0)).x(); y = lambda one: one.mapTo(d, QPoint(0, 0)).y()
    d.tabs.setCurrentIndex(0); pump(.05)
    first = [d.l2_ethernet, d.vlan_untagged, d.l3_none, d.l4_none, d.payload_none]
    return left, cut, layers, [x(one) for one in first], len({y(one) for one in first})
left("TG 0 - ens1f0np0"); say(got=dialog(w.open_add_stream_dialog, look)[0])
""")
    left, cut, layers, columns, rows = out["got"]
    assert not cut, "the flow label was cut"
    assert left and all(len(places) <= 2 for places in left.values()), left
    assert layers == ["MAC", "VLAN", "MPLS", "ARP", "IPv4", "IPv6", "ICMP", "IGMP",
                      "TCP", "UDP", "RoCEv2", "UEC", "Payload"]
    assert columns == sorted(columns) and rows == 1, "L2, VLAN, L3, L4, Payload in one row"
