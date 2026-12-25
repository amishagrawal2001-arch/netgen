"""The server tree on the left and the tables in the tabs beside it start on
one line and have the same header and rows, and nothing in that line is cut."""
import pytest

pytest.importorskip("PyQt5")
from tests.devices_window import run_devices  # noqa: E402

BEFORE = '''
def stream(sid):
    ps = {"name": sid, "enabled": True, "frame_type": "Fixed", "frame_size": "128",
          "VLAN": "Untagged", "L2": "Ethernet II", "L3": "IPv4", "L4": "UDP"}
    return {"stream_id": sid, "name": sid, "enabled": True, "status": "stopped",
            "protocol_selection": ps, "protocol_data": {}}
PORTS = [f"ens{n}f{f}np{f}" for n in range(1, 8) for f in (0, 1)][:13]
for s in SERVERS:
    s.answers["/api/interfaces"] = [port(p) for p in PORTS]
json.dump({"servers": [{"tg_id": n, "address": s.url, "online": True,
                        "interfaces": [port(p) for p in PORTS]}
                       for n, s in enumerate(SERVERS)], "devices": {},
           "streams": {"TG 0 - Port: ens1f0np0": [stream("one"), stream("two")]}},
          open(TMP + "/session.json", "w"))
has(SERVERS[0], row("a1", bgp_config=BGP, ospf_config=OSPF, isis_config=ISIS,
                    protocols=["BGP", "OSPF", "ISIS"]),
    row("a2", bgp_config=BGP, protocols=["BGP"]),
    row("a3", protocols=["VXLAN"], vxlan_config=dict(
        enabled=True, vni="5000", local_ip="10.7.0.1", remote_peers=["10.8.0.1"],
        udp_port=4789)))
SERVERS[0].answers["/api/l2/sessions"] = {"sessions": [
    {"session_id": n, "protocol": "lldp", "iface": "ens1f0np0", "running": True,
     "config": {}, "counters": {}} for n in ("s1", "s2")]}
SERVERS[0].answers["/api/stateful_tcp/sessions"] = {"sessions": [
    {"session_id": n, "role": "client", "protocol": "raw", "running": True,
     "config": {"dst_ip": "10.0.0.2", "dst_port": 5001}, "counters": {}}
    for n in ("s1", "s2")]}
SERVERS[0].answers["/api/preflight/check"] = {
    "summary": {"error": 2, "warning": 12, "ok": 5},
    "findings": [{"level": "error", "code": "X", "device_name": "a1", "message": "m"}]}
'''

MEASURE = '''
from PyQt5.QtWidgets import QTableView
tree, sub = w.server_tree, d.tab_widget
tree.topLevelItem(0).setExpanded(True)
wait(lambda: "12" in d.preflight_bar._warning_pill.text())
def place(widget, at=None):
    return widget.mapTo(w, at or QPoint(0, 0))
def measure(view):
    """[header's y, its height, height of a row, end of the table]"""
    if view is tree:
        head = tree.header()
        first = tree.topLevelItem(0)
        row = tree.visualItemRect(first.child(0)).y() - tree.visualItemRect(first).y()
    else:
        head = view.horizontalHeader()
        row = view.rowViewportPosition(1) - view.rowViewportPosition(0) if view.rowCount() > 1 else None
    return [place(head).y(), head.height(), row, place(view, QPoint(0, view.height())).y()]
def cut(view):
    head = view.horizontalHeader()
    return [view.horizontalHeaderItem(c).text() for c in range(head.count())
            if not view.isColumnHidden(c) and head.sectionSize(c) < head.sectionSizeHint(c)]
def beside():
    """What is wrong beside the sub-tabs."""
    line, wrong = sub.cornerWidget(), []
    bar = sub.tabBar()
    end = place(bar).x() + bar.tabRect(bar.count() - 1).right()
    if bar.sizeHint().width() > bar.width(): wrong.append("tabs are cut")
    if place(line).x() <= end: wrong.append("over the tabs")
    if place(line).x() + line.width() > place(d).x() + d.width(): wrong.append("outside")
    end = 0
    for one in sorted((c for c in line.currentWidget().findChildren(QWidget)
                       if c.isVisible() and c.parent() is line.currentWidget()), key=lambda c: c.x()):
        if one.width() < one.minimumSizeHint().width(): wrong.append(f"cut: {one}")
        if one.x() < end: wrong.append(f"over the one before: {one}")
        end = one.x() + one.width()
        if end > line.currentWidget().width(): wrong.append(f"outside: {one}")
        if one.y() < 0 or one.y() + one.height() > line.height(): wrong.append(f"too high: {one}")
    return wrong
def everything():
    found, wrong, short = {"tree": measure(tree)}, {}, {}
    def one(name, page):
        pump(.15)
        view = next(v for v in page.findChildren(QTableView) if v.isVisible())
        found[name], short[name] = measure(view), cut(view)
    for name in ("Streams", "L2 Emulation", "Stateful TCP"):
        one(name, tab(name))
    tab("Devices")
    for n in range(sub.count()):
        sub.setCurrentIndex(n); one("Devices/" + sub.tabText(n), sub.currentWidget())
        wrong[sub.tabText(n)] = beside()
    return dict(found=found, wrong=wrong, short=short)
'''


@pytest.fixture(scope="module")
def measured():
    return run_devices(MEASURE + '''
out = {}
for size in ((1713, 840), (1280, 720)):
    w.resize(*size); pump(.3)
    out["%dx%d" % size] = dict(everything(), left=w.top_section.sizes()[0])
w.top_section.setSizes([5000, 1]); pump(.3)     # as far as the user can drag it
out["narrow"] = everything()
say(**out)
''', BEFORE)


@pytest.mark.parametrize("size", ["1713x840", "1280x720", "narrow"])
def test_all_tables_start_on_one_line_with_the_same_rows(measured, size):
    found = measured[size]["found"]
    y, head, row, end = found.pop("tree")
    assert len(found) == 9 and head == 28 and row == 30
    for name, (its_y, its_head, its_row, its_end) in found.items():
        assert (its_y, its_head, its_row or row) == (y, head, row), name
        if name not in ("L2 Emulation", "Stateful TCP"):    # no buttons below
            assert its_end == end, name


@pytest.mark.parametrize("size", ["1713x840", "1280x720", "narrow"])
def test_nothing_is_cut_beside_the_sub_tabs(measured, size):
    assert not any(measured[size]["wrong"].values()), measured[size]["wrong"]


def test_the_names_of_the_columns_can_be_read(measured):
    # The two stretch into what is left of a narrow window
    for name, short in measured["1713x840"]["short"].items():
        assert not short, name


def test_the_tree_keeps_its_width_in_a_small_window(measured):
    """The line beside the sub-tabs was so wide that it took it from there."""
    assert measured["1280x720"]["left"] == measured["1713x840"]["left"]


def test_they_are_on_one_line_in_the_style_of_a_mac():
    """There a layout puts tabs 2 px higher than other things. Nothing is
    painted here: without a real screen this style can't."""
    from PyQt5.QtWidgets import QStyleFactory
    if "macintosh" not in QStyleFactory.keys():
        pytest.skip("only a Mac has this style")
    out = run_devices(MEASURE + "say(**everything())", BEFORE, '''
app.setStyle("macintosh")
def show(self, show=TrafficGeneratorClient.show):
    self.setUpdatesEnabled(False); self.server_tree.setAnimated(False); show(self)
TrafficGeneratorClient.show = show
''')
    y, head, row, _end = out["found"].pop("tree")
    for name, (its_y, its_head, its_row, _) in out["found"].items():
        assert (its_y, its_head, its_row or row) == (y, head, row), name
    assert not any(out["wrong"].values()), out["wrong"]


def test_the_line_follows_the_sub_tab_and_a_filter_works_there():
    out = run_devices(MEASURE + '''
tab("Devices"); shown = {}
for n, name in enumerate(("device", "bgp", "ospf", "isis", "dhcp", "vxlan")):
    sub.setCurrentIndex(n); pump(.1)
    fields = [f for f in sub.cornerWidget().findChildren(QLineEdit) if f.isVisible()]
    shown[name] = fields == [getattr(d, f"_{name}_filter_input")]
sub.setCurrentIndex(1); d._bgp_filter_input.setText("a2"); pump(.1)
t = d.bgp_table
say(shown=shown, names=sorted({t.item(r, 0).text() for r in range(t.rowCount()) if not t.isRowHidden(r)}))
''', BEFORE)
    assert out["shown"] and all(out["shown"].values()), out["shown"]
    assert out["names"] == ["a2"]


def test_more_findings_do_not_push_the_filter_out():
    """Their text grows while the window keeps its size."""
    out = run_devices(MEASURE + '''
w.resize(1280, 720); tab("Devices"); pump(.3); bar = d.preflight_bar
said = {}
for n in (0, 7, 888):
    bar._apply_summary({"summary": {"error": n, "warning": n, "ok": n}}); pump(.2)
    said[n] = beside()
say(said=said, room=d._device_filter_input.width())
''', BEFORE)
    assert not any(out["said"].values()), out["said"]
    assert out["room"] >= 90
