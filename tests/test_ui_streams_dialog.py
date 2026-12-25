"""Add Stream and Edit Stream: what the user typed is what is stored."""
import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402

DIALOG = """
def fill(open_it, change):
    '''Open the stream dialog, change it as a user does and press Save.
    False when it did not open, or did not close.'''
    closed = []
    def go():
        d = app.activeModalWidget()
        if d is None:
            return QTimer.singleShot(20, go)
        change(d)
        d.buttons.button(QDialogButtonBox.Ok).click()
        closed.append(not d.isVisible())
        if d.isVisible():
            d.reject()
    QTimer.singleShot(0, go); open_it()
    wait(lambda: w.stream_table.rowCount() == len(stored())); pump(.1)
    return closed == [True]
def pick(i=0):
    w.server_tree.clearSelection()
    w.server_tree.topLevelItem(0).child(i).setSelected(True); pump(.2)
def add(change):
    pick(); return fill(w.open_add_stream_dialog, change)
def stored():
    return [s for l in w.streams.values() for s in l]
def names():
    return [(s["name"], s["protocol_selection"]["name"]) for s in stored()]
"""


def test_the_name_that_was_typed_is_kept():
    out = run_client(DIALOG + """
def new(name, l4):
    def change(d):
        d.stream_name.setText(name); d.l2_ethernet.setChecked(True)
        d.l3_ipv4.setChecked(True); getattr(d, l4).setChecked(True)
    return change
add(new("bgp-flood", "l4_udp")); add(new("web", "l4_tcp"))
add(new("video", "l4_udp"))
first, l4 = names(), [s["protocol_selection"]["L4"] for s in stored()]
w.stream_table.selectRow(0); fill(w.edit_selected_stream, lambda d: None)
kept = names()
w.stream_table.selectRow(0)
fill(w.edit_selected_stream, lambda d: d.stream_name.setText("other"))
say(first=first, l4=l4, kept=kept, renamed=names()[0], boxes=BOXES)
""")
    assert [n[0] for n in out["first"]] == ["bgp-flood", "web", "video"]
    assert out["l4"] == ["UDP", "TCP", "UDP"]
    assert out["kept"] == out["first"]
    assert out["renamed"] == ["other", "other"]
    assert out["boxes"] == []


def test_a_new_stream_can_be_started_right_away():
    out = run_client(DIALOG + """
out = {}
def udp(d):
    d.stream_name.setText("one"); d.l2_ethernet.setChecked(True)
    d.l3_ipv4.setChecked(True); d.l4_udp.setChecked(True)
out["added"] = add(udp); out["enabled"] = stored()[0]["enabled"]
SERVERS[0].answers["/api/traffic/start"] = {"message": "ok", "started_streams": []}
w.stream_table.selectRow(0); w.start_stream()
out["sent"] = wait(lambda: any("/api/traffic/start" in r[1] for r in SERVERS[0].asked))
out["boxes"] = BOXES[:]; BOXES.clear()
def off(d):
    d.enabled_checkbox.setChecked(False)
w.stream_table.selectRow(0); out["edited"] = fill(w.edit_selected_stream, off)
out["seen"] = []
w.stream_table.selectRow(0)
fill(w.edit_selected_stream, lambda d: out["seen"].append(d.enabled_checkbox.isChecked()))
pump(.8)     # the table shows an edit after half a second
w.stream_table.selectRow(0); w.start_stream(); pump(.3); out["told"] = BOXES[-1:]
say(**out)
""")
    assert out["added"] and out["enabled"] is True
    assert out["sent"], "Start said that the stream is disabled"
    assert not out["boxes"], out["boxes"]
    assert out["edited"] and out["seen"] == [False], "an edit keeps what was chosen"
    assert "Enabled column" in str(out["told"])


def test_a_rate_duration_or_vlan_out_of_range_is_not_saved():
    out = run_client(DIALOG + """
bad = {}
def case(name, change):
    BOXES.clear(); closed = add(change)
    bad[name] = closed, BOXES[0][2] if BOXES else ""    # then Cancel asks as well
case("rate", lambda d: d.stream_pps_rate.clear())
def bit(d):
    d.rate_type_dropdown.setCurrentText("Bit Rate"); d.stream_bit_rate.setText("0")
case("bit", bit)
def seconds(d):
    d.duration_mode_dropdown.setCurrentText("Seconds")
    d.stream_duration_field.clear()
case("seconds", seconds)
def vlan(d):
    d.vlan_tagged.setChecked(True); d.vlan_id_field.setText("5000")
    say(red="#dc2626" in d.vlan_id_field.styleSheet())
case("vlan", vlan)
def unused(d):      # none of these is used by this stream
    d.stream_bit_rate.clear(); d.stream_load_percentage.clear()
    d.stream_duration_field.clear(); d.vlan_id_field.setText("5000")
none = len(stored())
case("unused", unused)
say(bad=bad, none=none, one=len(stored()))
""")
    for name, text in [("rate", "Packets Per Second (PPS): must be a number "
                                "from 1 to 1000000000"),
                       ("bit", "Bit Rate (Mbps): must be a number from 1"),
                       ("seconds", "Duration (Seconds): must be a number "
                                   "from 1 to 86400"),
                       ("vlan", "VLAN ID: must be a number from 1 to 4094")]:
        assert out["bad"][name][0] is False, name
        assert text in out["bad"][name][1]
    assert out["red"] and out["none"] == 0
    assert out["bad"]["unused"] == [True, ""] and out["one"] == 1


def test_the_tpid_tick_and_a_new_duration_survive_an_edit():
    """An endless stream was opened with an empty duration, so choosing
    Seconds was enough to store none, and none means endless."""
    out = run_client(DIALOG + """
def tpid(d):
    d.vlan_tagged.setChecked(True); d.vlan_id_field.setText("100")
    d.override_tpid_checkbox.setChecked(True); d.tpid_field.setText("88 A8")
add(tpid)
w.stream_table.selectRow(0)
def look(d):
    say(tick=d.override_tpid_checkbox.isChecked(), tpid=d.tpid_field.text())
    d.duration_mode_dropdown.setCurrentText("Seconds")
closed = fill(w.edit_selected_stream, look)
s = stored()[0]
say(closed=closed, sent=s["override_settings"]["override_vlan_tpid"],
    seconds=s["protocol_selection"]["stream_duration_seconds"])
""")
    assert out["tick"] is True and out["tpid"] == "88 A8"
    assert out["closed"] and out["sent"] is True and out["seconds"] == "10"


@pytest.fixture
def dialog(qapp):
    from widgets.stream_dialog import AddStreamDialog
    dlg = AddStreamDialog(parent=None, interface="TG 0 - Port: ens1f0np0")
    yield dlg
    dlg.close()


def _choose(dlg, key):
    dlg.template_combo.setCurrentIndex(dlg.template_combo.findData(key))
    return (dlg.rate_type_dropdown.currentText(), dlg.stream_pps_rate.text(),
            dlg._traffic_template_summary.text())


@pytest.mark.parametrize("key, pps", [
    ("dpdk_loopback_check", "100000"), ("latency_probe", "1000"),
    ("icmp_echo", "100"), ("tcp_baseline", "1000"),
    ("tcp_src_port_sweep_1k", "10000"), ("tcp_dst_port_sweep_1k", "10000"),
    ("tcp_5tuple_sweep_rss", "50000")])
def test_a_template_with_a_rate_leaves_line_rate(dialog, key, pps):
    assert _choose(dialog, "udp_line_rate_64b")[0] == "Line Rate"
    rate, got, summary = _choose(dialog, key)
    assert (rate, got) == ("Packets Per Second (PPS)", pps)
    assert "failed to apply" not in summary


def test_every_template_applies_and_names_a_rate_of_the_dialog(dialog):
    from utils.traffic_templates import get_stream_data, list_templates
    for key in (t["key"] for t in list_templates()):
        assert "failed to apply" not in _choose(dialog, key)[2], key
        want = get_stream_data(key).get("stream_rate_type")
        assert dialog.rate_type_dropdown.currentText() == want, key
