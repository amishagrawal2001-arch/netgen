"""The filter above the server tree: what it shows, and that nothing it hides
stays selected. And how a selected row of the tree looks."""
import pytest

pytest.importorskip("PyQt5")
from tests.ui_stream_ports import run  # noqa: E402

HELP = '''
F = w._port_filter_input
def shown():
    """{server: (is it open, [its ports])} of what can be seen in the tree"""
    found = {}
    for n in range(tree.topLevelItemCount()):
        s = tree.topLevelItem(n)
        if not s.isHidden():
            found[f"TG {n}"] = [s.isExpanded(), [s.child(i).text(0) for i in range(s.childCount()) if not s.child(i).isHidden()]]
    return found
def typed(text): F.setText(text); pump(.4); return shown()
def picked():
    """What is selected, also when it is hidden: selectedItems() leaves that out"""
    items = [tree.itemFromIndex(i) for i in tree.selectionModel().selectedRows()]
    return sorted((f"TG {tree.indexOfTopLevelItem(i.parent())} - {i.text(0)}" if i.parent() else f"TG {tree.indexOfTopLevelItem(i)}" for i in items), key=lambda one: (" - " not in one, one))
def rebuild(): w.update_server_tree(); pump(.3)
'''
PORTS = ["ens1f0np0", "ens1f1np1", "ens2f0np0", "ens3f0"]


def test_it_finds_ports_and_servers():
    out = run(HELP + '''
tree.topLevelItem(1).setExpanded(True); before = shown()
address = SERVERS[1].url.split("//")[1]
say(before=before, port=typed("ENS1F"), one=typed("ens3"), server=typed("tg 1"), address=typed(address),
    both=typed("TG 0 - ens2"), none=typed("nowhere"), after=typed(""), text=F.placeholderText())
''')
    assert out["before"] == {"TG 0": [False, PORTS], "TG 1": [True, PORTS]}
    assert out["port"] == {f"TG {n}": [True, PORTS[:2]] for n in (0, 1)}
    assert out["one"] == {f"TG {n}": [True, ["ens3f0"]] for n in (0, 1)}
    assert out["server"] == out["address"] == {"TG 1": [True, PORTS]}
    assert out["both"] == {"TG 0": [True, ["ens2f0np0"]]}
    assert out["none"] == {}
    assert out["after"] == out["before"]
    assert out["text"] == "Port / server …"


def test_nothing_hidden_stays_selected():
    """Add Stream, Start and the others go by the selection."""
    out = run(HELP + '''
left("TG 0 - ens1f0np0", "TG 0 - ens3f0", "TG 1"); before = picked()
typed("ens3"); port = picked(), w._selected_port_names()
typed("ens2"); none = picked()
def click(item): tree.setCurrentItem(item); pump(.3)
typed(""); click(tree.topLevelItem(0).child(0)); typed("ens2"); again = [picked()]
rebuild(); again.append(picked())           # it selects the current one again
typed(""); again.append(picked()); rebuild(); again.append(picked()); click(tree.topLevelItem(1)); typed("tg 0"); server = [picked()]
rebuild(); server.append(picked())
typed(""); click(tree.topLevelItem(0).child(2)); typed("ens2"); rebuild(); kept = picked()
say(before=before, port=port, none=none, again=again, server=server, kept=kept)
''')
    assert out["before"] == ["TG 0 - ens1f0np0", "TG 0 - ens3f0", "TG 1"]
    assert out["port"] == [["TG 0 - ens3f0", "TG 1"], ["TG 0 - ens3f0"]]
    assert out["none"] == ["TG 1"]
    assert out["again"] == [[], [], [], []] and out["server"] == [[], []]
    assert out["kept"] == ["TG 0 - ens2f0np0"]


def test_a_hidden_port_is_not_selected_by_select_all():
    out = run(HELP + '''
typed("ens2"); tree.setFocus(); tree.selectAll(); pump(.3); say(all=picked())
''')
    assert out["all"] == ["TG 0 - ens2f0np0", "TG 1 - ens2f0np0", "TG 0", "TG 1"]


def test_it_holds_when_the_tree_is_built_again():
    """New servers, new ports, other states of the ports."""
    out = run(HELP + '''
tick = lambda: tree.itemWidget(tree.topLevelItem(0), 2).isChecked()
tree.itemWidget(tree.topLevelItem(0), 2).setChecked(True); pump(.3)
server = w.server_interfaces[0]
typed(SERVERS[1].url[-5:]); hidden = shown()
rebuild(); built = shown(); ticked = tick(), server in w.selected_servers
w.show_port_states(w.server_interfaces[1], cards(1)); pump(.1); states = shown()
SERVERS.append(Server())
w.server_interfaces.append({"tg_id": "2", "address": SERVERS[2].url, "online": True, "interfaces": cards(1)})
typed("ens3"); rebuild(); new = shown()
w.server_interfaces[1]["interfaces"].append(port("ens3f9")); rebuild(); more = shown()
say(hidden=hidden, built=built, ticked=ticked, states=states, new=new, more=more, after=typed(""), end=tick())
''')
    one = {"TG 1": [True, PORTS]}
    assert out["hidden"] == out["built"] == out["states"] == one
    assert out["ticked"] == [True, True] and out["end"]
    assert out["new"] == {f"TG {n}": [True, ["ens3f0"]] for n in (0, 1, 2)}
    assert out["more"]["TG 1"] == [True, ["ens3f0", "ens3f9"]]
    assert [is_open for is_open, _ in out["after"].values()] == [False] * 3


def test_refresh_and_a_retry_keep_the_filter():
    """The ports are asked for again: the list and the selection stay."""
    out = run(HELP + '''
left("TG 1 - ens2f0np0"); typed("ens2"); seen = []
w.refresh_selected_server_interfaces(); seen.append(sorted(shown()))
wait(w.refresh_interface_button.isEnabled); pump(.3)
refreshed, now = shown(), picked()
w.retry_server_connection(w.server_interfaces[0]); pump(1)
say(seen=seen, refreshed=refreshed, now=now, retried=shown())
''')
    want = {f"TG {n}": [True, ["ens2f0np0"]] for n in (0, 1)}
    assert out["seen"] == [["TG 0", "TG 1"]]
    assert out["refreshed"] == out["retried"] == want
    assert out["now"] == ["TG 1 - ens2f0np0"]


def test_a_port_that_a_dialog_selects_is_shown():
    """After Add Device on a port that the filter hides, the tables and the
    tree show that port too."""
    out = run(HELP + '''
from widgets.port_picker import show_port_too
left("TG 0 - ens1f0np0"); typed("ens1")
show_port_too(w, "TG 1 - ens3f0"); pump(.3)
say(picked=picked(), text=F.text(), shown=shown())
''')
    assert out["picked"] == ["TG 0 - ens1f0np0", "TG 1 - ens3f0"]
    assert out["text"] == ""
    assert out["shown"] == {f"TG {n}": [True, PORTS] for n in (0, 1)}


LOOK = '''
from collections import Counter
def light(c):
    def part(v): v /= 255; return v / 12.92 if v <= .03928 else ((v + .055) / 1.055) ** 2.4
    return .2126 * part(c.red()) + .7152 * part(c.green()) + .0722 * part(c.blue())
def contrast(a, b):
    a, b = sorted((light(a), light(b))); return (b + .05) / (a + .05)
def drawn(area):
    """[the most frequent colour there, the best contrast to it]"""
    view = tree.viewport(); image = view.grab(area).toImage()
    pixels = Counter(image.pixel(x, y) for x in range(image.width()) for y in range(image.height()))
    back = QColor(pixels.most_common(1)[0][0])
    return [back.name(), round(max(contrast(QColor(p), back) for p in pixels), 1)]
def parts(n):
    item = tree.topLevelItem(n); cell = tree.visualItemRect(item)
    name = tree.itemWidget(item, 0).findChild(QLabel, "serverName")
    at = name.mapTo(tree.viewport(), QPoint(0, 0))
    return dict(arrow=drawn(QRect(0, cell.y(), cell.x(), cell.height())), name=drawn(QRect(at, name.size())),
                address=drawn(QRect(tree.columnViewportPosition(1) + 4, cell.y(), tree.columnWidth(1) - 8, cell.height())))
def dress(dark):
    p = QPalette()
    for role, bright, dim in ((QPalette.Window, "#ececec", "#323232"), (QPalette.WindowText, "#000000", "#ffffff"),
            (QPalette.Base, "#ffffff", "#1e1e1e"), (QPalette.Text, "#000000", "#ffffff"), (QPalette.Button, "#ececec", "#323232"),
            (QPalette.ButtonText, "#000000", "#ffffff")):
        p.setColor(role, QColor(dim if dark else bright))
    app.setPalette(p); pump(.2)
'''


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_a_selected_server_can_be_read(dark):
    """It was black on blue, and the arrow stood on another blue."""
    out = run(HELP + LOOK + f'''
dress({dark}); w.server_interfaces[1]["online"] = False; rebuild()
left("TG 0"); first = [parts(0), parts(1)]
tree.setCurrentItem(tree.topLevelItem(1)); pump(.3); second = [parts(1), parts(0)]
rebuild(); say(first=first, second=second, built=parts(1))
''')
    for selected in (out["first"][0], out["second"][0], out["built"]):
        assert {back for back, _ in selected.values()} == {"#2563eb"}
        assert selected["name"][1] >= 4.5 and selected["address"][1] >= 4.5
    assert out["first"][0]["arrow"][1] >= 4.5       # an arrow is there
    for other in (out["first"][1], out["second"][1]):
        assert other["name"][0] in ("#ffffff", "#f5f7fa")
        assert other["name"][1] >= 7


def test_the_header_of_the_tree_is_like_those_beside_it():
    out = run('''
head, beside = tree.header(), T.horizontalHeader()
def look(h):
    image = h.grab().toImage()
    return image.pixelColor(h.width() - 12, 3).name()
text = [tree.headerItem().text(c) for c in range(3)]
say(text=text, colours=[look(head), look(beside)],
    cut=[t for c, t in enumerate(text) if head.sectionSize(c) < head.sectionSizeHint(c)])
''')
    assert out["text"] == ["TG ID/Interface", "Address", "Select"]
    assert out["cut"] == []
    assert out["colours"][0] == out["colours"][1]


def test_new_streams_take_the_mac_that_the_card_has_now():
    """A device without a VLAN gives the card its own MAC. The client kept that
    one when the device was gone, and streams went to a MAC that nobody has."""
    out = run(HELP + '''
from utils.stream_ports import mac_in
server = w.server_interfaces[0]; seen = []
for its, mtu in (("02:77:48:24:fe:78", 9000), ("02:00:00:00:00:31", 1500), ("", 1500)):
    ports = [dict(one, mac_address=its, mtu=mtu) if one["name"] == "ens1f0np0" else one for one in cards(0)]
    SERVERS[0].answers["/api/interfaces"] = ports; pump(.3); w.show_port_states(server, ports)
    seen.append([mac_in(w.server_interfaces, "TG 0 - ens1f0np0"),
                 next(one["mtu"] for one in server["interfaces"] if one["name"] == "ens1f0np0")])
say(seen=seen)
''')
    # Without an answer, for example while DPDK has the card, the last one stays
    assert out["seen"] == [["02:77:48:24:fe:78", 9000], ["02:00:00:00:00:31", 1500], ["02:00:00:00:00:31", 1500]]


def test_the_tree_follows_the_ports_of_the_server():
    """The tunnel of a device stayed in the tree when the device was gone, and
    a new port only came with a refresh by hand."""
    out = run(HELP + '''
def names(n=0): return [tree.topLevelItem(n).child(i).text(0) for i in range(tree.topLevelItem(n).childCount())]
def poll(ports, times=1):
    SERVERS[0].answers["/api/interfaces"] = ports; pump(.3)      # the client asks by itself, too
    for _ in range(times): w.show_port_states(server, ports)
    return names()
server = w.server_interfaces[0]; all_ports = cards(0); tree.topLevelItem(0).setExpanded(True)
w.streams["TG 0 - Port: ens2f0np0"] = [{"stream_id": "s", "name": "s"}]; left("TG 0 - ens1f0np0")
new = poll(all_ports[:1] + [port("br77"), port("br77"), {"name": "vrf-1", "status": "up"}] + all_ports[1:]); known = [p["name"] for p in server["interfaces"]]
once = poll(all_ports); twice = poll(all_ports); after = [p["name"] for p in server["interfaces"]]
away = poll([p for p in all_ports if p["name"] not in ("ens2f0np0", "ens3f0")], 3)
rebuild(); built = names(); chosen = picked(); back = poll(all_ports)
w.removed_interfaces.add("TG 0 - ens3f0"); rebuild(); removed = poll(all_ports)
w.removed_interfaces.clear(); typed("ens1"); poll(all_ports + [port("br88"), port("ens1f9")]); filtered = shown()
say(new=new, known=known, once=once, twice=twice, after=after, away=away, built=built, chosen=chosen, back=back,
    removed=removed, filtered=filtered, other=names(1), open=tree.topLevelItem(0).isExpanded())
''')
    assert out["new"] == out["known"] == out["once"] == PORTS[:1] + ["br77"] + PORTS[1:]
    assert out["twice"] == out["after"] == out["other"] == PORTS
    assert sorted(out["away"]) == sorted(out["built"]) == PORTS[:3]     # a stream is on ens2f0np0
    assert out["chosen"] == ["TG 0 - ens1f0np0"] and out["open"]
    assert sorted(out["back"]) == PORTS and "ens3f0" not in out["removed"]
    assert out["filtered"]["TG 0"][1] == ["ens1f0np0", "ens1f1np1", "ens1f9"]


def test_old_errors_of_a_port_are_not_shown_as_new():
    """A card counts since it was set up: 26 million errors stood beside 0
    frames when the client had just been opened."""
    out = run(HELP + '''
S = w.statistics_table; name = "TG 0 - ens1f0np0"
rows = [S.verticalHeaderItem(r).text() for r in range(S.rowCount())]; line = rows.index("Errors")
def errors(n):
    some = cards(0); some[0]["errors"] = n; SERVERS[0].answers["/api/interfaces"] = some; pump(.2)
    w._pending_stats_data = {SERVERS[0].url: {"server": w.server_interfaces[0], "interfaces": some, "streams": []}}
    w._on_stats_fetch_finished()
    col = next(c for c in range(S.columnCount()) if S.horizontalHeaderItem(c).text() == name)
    return S.item(line, col).text(), S.item(line, col).toolTip().splitlines()[-1]
w._iface_baselines = {}
say(first=errors(26320064), more=errors(26320069), restarted=errors(3), then=errors(4))
''')
    assert out["first"] == ["0", "The port counts 26,320,064 since it was set up."]
    assert out["more"][0] == "5" and out["restarted"][0] == "0" and out["then"][0] == "1"
